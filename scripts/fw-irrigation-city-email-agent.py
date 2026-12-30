#!/usr/bin/env python3
"""FW Irrigation City Email Agent: files every City email on its job and recommends what to do.

One of the FW irrigation agents (roster and deadlines in fw_ledger.py). Its
whole job, and nothing else:

  1. Read every email from the City's mail domain in the irrigation mailbox
     that it has not handled yet. The domain is private: it lives in the
     Supabase state below, beside the rules, not in this repo.
  2. Match it to the job in fw_jobs (work order, then Opp #, then address).
  3. Say what the City is asking and what we should do about it, using the
     owner's standing answers to the usual City questions.
  4. Write that to the job's event log, open a decision task for the owner
     when the email needs her call, and hand routine follow-ups (enter a PO,
     check a correction) to the agent that owns them, each with a deadline.
  5. Post one Teams message listing what it filed.

It never replies to the City, never changes Aspire, never drafts email. The
owner's standing rule is that a City email is reported with a recommendation
before anyone acts on it. Its own deadline is "report-city-email" in
fw_ledger.DEADLINES; each item records how long the report took.

fw-irrigation-monitor.py still creates the Aspire opportunity and the Teams
card for a new quote request. This agent does not duplicate that: for a new
request it files the event and leaves the opportunity to the monitor.

  python3 fw-irrigation-city-email-agent.py              # normal run
  python3 fw-irrigation-city-email-agent.py --dry-run    # classify and print; write and post nothing
  python3 fw-irrigation-city-email-agent.py --overdue    # deadline report: post overdue tasks (twice a day)
"""
import importlib.util
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db         # noqa: E402
import fw_ledger  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = "city-mail"
DRY_RUN = "--dry-run" in sys.argv
OVERDUE = "--overdue" in sys.argv
LOOKBACK_MINUTES = int(os.environ.get("FW_MAIL_LOOKBACK_MINUTES") or 5760)  # 4 days: covers weekends and holidays; dedupe stops repeats
MODEL = os.environ.get("FW_MAIL_MODEL", "claude-sonnet-4-6")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mon = _load("fw_monitor", "fw-irrigation-monitor.py")      # Graph + parsing helpers
outbox = _load("fw_outbox", "fw-teams-outbox.py")           # Teams card + post


IN_CI = bool(os.environ.get("GITHUB_ACTIONS"))
DRYRUN_KEY = "fw-city-mail-dryrun"     # private: where a CI dry run leaves its results


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def log_private(msg):
    """Mail content. This repo's Actions logs are public, so on GitHub it is
    never printed: only on a local run."""
    if not IN_CI:
        log(msg)


# ------------------------------------------------------------- mailbox ---

def city_messages(token):
    since = (datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = (f"https://graph.microsoft.com/v1.0/users/{mon.MAILBOX}/messages"
           f"?$filter=receivedDateTime%20ge%20{since}"
           f"&$select=id,internetMessageId,conversationId,subject,from,receivedDateTime,webLink"
           f"&$orderby=receivedDateTime%20asc&$top=200")
    out = []
    while url:
        page = mon.graph_get(token, url) or {}
        for m in page.get("value", []):
            sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "").lower()
            if sender.endswith("@" + sender_domain()):
                out.append(m)
        url = page.get("@odata.nextLink")
    return out


# ------------------------------------------------------------- matching ---

def _street_key(s):
    m = re.search(r"\b(\d{3,6})\s+(?:[NSEW]\.?\s+)?([A-Za-z]+)", s or "")
    return f"{m.group(1)} {m.group(2).lower()}" if m else None


def candidates(subject, text, jobs):
    """Jobs this email could be about, best first. Work order is the City's own
    key, but it is reused on return visits, so every job carrying it is
    offered and the newest comes first."""
    found, seen = [], set()

    def add(j):
        if j["id"] not in seen:
            seen.add(j["id"]); found.append(j)

    blob = f"{subject}\n{text}"
    for wo in dict.fromkeys(re.findall(r"\b(\d{2}-\d{5,6})\b", blob)):
        for j in jobs:
            if j.get("work_order") == wo:
                add(j)
    for num in dict.fromkeys(re.findall(r"#\s?(\d{4,5})\b", blob)):
        for j in jobs:
            if j["opp_number"] == int(num):
                add(j)
    keys = {k for k in (_street_key(subject), _street_key(text[:600])) if k}
    for j in jobs:
        if _street_key(j.get("address")) in keys:
            add(j)
    return found[:5]


def describe(j):
    if DRY_RUN:
        ev, tasks = [], []
    else:
        ev = fw_ledger.recent_events(j["id"], 5)
        tasks = db._request("GET", f"fw_tasks?job_id=eq.{j['id']}&status=eq.open&select=owner,action") or []
    return {
        "opp_number": j["opp_number"], "address": j.get("address"), "work_order": j.get("work_order"),
        "po_on_file": j.get("po"), "aspire_status": (j.get("facts") or {}).get("aspire_status"),
        "created": (j.get("facts") or {}).get("created"), "emergency": j.get("emergency"),
        "recent_events": [f"{e['at'][:10]} {e['agent']}: {e['summary']}" for e in ev],
        "open_tasks": [f"{t['owner']}: {t['action']}" for t in tasks],
    }


# ------------------------------------------------------------- classify ---

# The agent's instructions (the owner's standing answers to the usual City
# questions, the agents it may hand work to, and the JSON it must return) are
# business rules, so they live in the private Supabase state key
# fw-city-mail-rules ({"rules": "..."}), not in this public repo. Edit them
# there; the agent refuses to run without them rather than guess.
RULES_KEY = "fw-city-mail-rules"


_CONFIG = None


def _config():
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = db.load_state(RULES_KEY, {}) or {}
    return _CONFIG


def load_rules():
    rules = (_config().get("rules") or "").strip()
    if not rules:
        raise SystemExit(f"Supabase state {RULES_KEY} is empty; the agent has no instructions")
    return rules


def sender_domain():
    dom = (_config().get("sender_domain") or "").strip().lower().lstrip("@")
    if not dom:
        raise SystemExit(f"Supabase state {RULES_KEY} has no sender_domain; cannot tell City mail apart")
    return dom


def classify(subject, top, full_text, cands, received=None, later=None):
    payload = {
        "model": MODEL, "max_tokens": 700, "system": load_rules(),
        "messages": [{"role": "user", "content": json.dumps({
            "received": received,
            "subject": subject,
            "new_text": top[:3000],
            "later_emails_same_work_order": later or [],
            "quoted_history": full_text[len(top):len(top) + 3000],
            "candidate_jobs": [describe(j) for j in cands],
        }, default=str)}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(),
        headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        out = json.loads(r.read().decode())
    text = "".join(b.get("text", "") for b in out.get("content", []))
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0))


# ----------------------------------------------------------------- run ---

def post(lines, mention):
    text = "\n".join(lines)
    if DRY_RUN:
        log(f"WOULD POST {len(lines)} line(s)" + (" with @mention" if mention else ""))
        log_private(text)
        if IN_CI:
            db.save_state(DRYRUN_KEY, {"at": datetime.now(timezone.utc).isoformat(),
                                       "mention": mention, "lines": lines})
            log(f"dry-run results saved privately to Supabase state {DRYRUN_KEY}")
        return
    if outbox.WEBHOOK:
        outbox.post(outbox.card(text, mention))
    else:                                    # local run: go through the outbox workflow
        outbox.queue(text, mention)


WO_RE = re.compile(r"\b(\d{2}-\d{5,7})\b")


# Evelin, 2026-12-30: City work order numbers mean nothing to her and the City
# reuses them, so they never appear in a Teams post (the model sometimes
# quotes them anyway).
_WO_PHRASE = re.compile(
    r"\s*(?:\bfor\s+|\bon\s+|\()?\b(?:WO|work\s+order)\s*(?:#|no\.?|number)?\s*:?\s*\d{2}-\d{5,7}\)?", re.I)


def no_wo(text):
    text = _WO_PHRASE.sub("", text or "")
    text = WO_RE.sub("", text)
    return re.sub(r"\s{2,}", " ", re.sub(r"\s+([,.;:)])", r"\1", text)).strip()


def load_body(token, m):
    full = mon.fetch_full(token, m["id"])
    body = mon.html_to_text(((full or {}).get("body") or {}).get("content") or "")
    m["_body"], m["_top"] = body, mon.top_of_message(body)
    m["_wos"] = set(WO_RE.findall((m.get("subject") or "") + " " + m["_top"]))


CITY_TEXT_MAX = 1500


def city_text(top):
    """The City's own new words, without image placeholders or blank runs."""
    text = re.sub(r"\[cid:[^\]]*\]", "", top or "")
    text = "\n".join(s for s in (line.strip() for line in text.splitlines()) if s)
    return text[:CITY_TEXT_MAX].rstrip()


def event_payload(m, res, late):
    """What goes on the job's City-email event. It holds mail content: it lives
    in the private database and is never printed."""
    sender = (m.get("from") or {}).get("emailAddress") or {}
    return {"subject": m.get("subject") or "", "web_link": m.get("webLink"), "po": res.get("po"),
            "work_order": res.get("work_order"), "report_late": late,
            # for drafting a reply on a machine that cannot read mail
            "graph_id": m.get("id"), "conversation_id": m.get("conversationId"),
            "received": m.get("receivedDateTime"), "sender": sender.get("name"),
            "city_text": city_text(m.get("_top"))}


def handoffs_of(res):
    """The classifier's handoffs. A judgment call gets no reply draft, and a
    reply draft always goes to the coordinator."""
    out = []
    for h in res.get("handoffs") or []:
        if h.get("kind") == fw_ledger.REPLY_KIND:
            if res.get("needs_evelin"):
                continue
            h = dict(h, owner=fw_ledger.DEADLINES[fw_ledger.REPLY_KIND][0])
        out.append(h)
    return out


def file_message(token, m, jobs, later=None):
    body, top = m["_body"], m["_top"]
    subject = m.get("subject") or ""
    cands = candidates(subject, top + "\n" + body[:1500], jobs)
    res = classify(subject, top, body, cands, m.get("receivedDateTime"), later)

    job = next((j for j in cands if j["opp_number"] == res.get("opp_number")), None)
    received = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00"))
    due = fw_ledger.due_for("report-city-email", received)
    late = datetime.now(timezone.utc) > due
    where = f"#{job['opp_number']} {job['address']}" if job else "(no job matched)"
    line = f"- {where}: {no_wo(res['summary'])}\n   Recommend: {no_wo(res['recommendation'])}"

    if DRY_RUN:
        log(f"{res['kind']}: matched={'yes' if job else 'no'} needs_owner={bool(res.get('needs_evelin'))} "
            f"handoffs={len(res.get('handoffs') or [])}")
        log_private(f"  {line} | handoffs={res.get('handoffs')}")
        return line, bool(res.get("needs_evelin"))

    jid = job["id"] if job else None
    ref = m.get("internetMessageId") or m["id"]
    fw_ledger.add_event(AGENT, f"city-{res['kind']}", line, jid, ref,
                        event_payload(m, res, late))
    extra = []
    if res.get("needs_evelin"):
        t = fw_ledger.add_task("evelin", f"Decide: {res['recommendation']}", "decide-city-email",
                               jid, AGENT, ref)
        if t:
            extra.append(f"   Your call, due {fw_ledger.fmt_due(t['due_at'])}")
    for h in handoffs_of(res):
        kind = h.get("kind") if h.get("kind") in fw_ledger.DEADLINES else "other"
        owner = h.get("owner") if h.get("owner") in fw_ledger.AGENTS else None
        t = fw_ledger.add_task(owner, h.get("action") or res["recommendation"], kind, jid, AGENT, ref)
        if t:
            extra.append(f"   {t['owner']}: {no_wo(t['action'])}, due {fw_ledger.fmt_due(t['due_at'])}")
    db.mark_processed(AGENT, [ref], note=res["kind"])
    return "\n".join([line] + extra), bool(res.get("needs_evelin"))


def run_mail():
    if not ANTHROPIC_KEY:
        raise SystemExit("ANTHROPIC_API_KEY not set")
    if DRY_RUN:                                   # in memory: touch no table
        jobs = [dict(r, id=r["opp_number"]) for r in fw_ledger.sync_from_aspire(write=False)]
    else:
        log(f"{len(fw_ledger.sync_from_aspire())} FW jobs synced from Aspire")
        jobs = db._request("GET", "fw_jobs?select=*&order=opp_number.desc&limit=1000") or []
    token = mon.get_token()
    msgs = city_messages(token)
    refs = [m.get("internetMessageId") or m["id"] for m in msgs]
    new = set(refs) if DRY_RUN else set(db.filter_unprocessed(AGENT, refs))
    todo = [m for m, r in zip(msgs, refs) if r in new]
    log(f"{len(msgs)} City email(s) in the window, {len(todo)} not yet filed")

    todo.sort(key=lambda m: m.get("receivedDateTime") or "")      # oldest first
    for m in todo:
        try:
            load_body(token, m)
        except Exception as e:
            m["_body"] = m["_top"] = ""; m["_wos"] = set()
            log(f"could not read one email: {type(e).__name__}")

    lines, mention = [], False
    for i, m in enumerate(todo):
        later = [{"received": n.get("receivedDateTime"), "subject": n.get("subject"),
                  "text": n["_top"][:800]}
                 for n in todo[i + 1:] if m["_wos"] & n["_wos"]]
        try:
            line, needs = file_message(token, m, jobs, later)
            lines.append(line); mention = mention or needs
        except Exception as e:                        # flag and continue
            log(f"could not file one email: {type(e).__name__}")
            log_private(f"  subject: {m.get('subject')}: {e}")
            lines.append(f"Could not file a City email ('{(m.get('subject') or '')[:80]}'); check it by hand.")
            mention = True
    if lines:
        # Every filing post @mentions Evelin so Teams notifies her (2026-12-29);
        # `mention` still marks whether one of them needs her decision.
        post([f"FW Irrigation City Email Agent: {len(todo)} new City email(s) filed"] + lines
             + [fw_ledger.next_surface_line()], True)
    return 0


def run_overdue():
    """The deadline report. Posted twice a business day by the workflow."""
    now = datetime.now(fw_ledger.CENTRAL)
    if not fw_ledger._open_day(now.date()):
        log("closed today; no deadline report")
        return 0
    over = fw_ledger.overdue_tasks()
    soon_cut = fw_ledger.add_business_hours(datetime.now(timezone.utc), 2).isoformat()
    soon = [t for t in fw_ledger.open_tasks() if t["due_at"] <= soon_cut and t not in over]
    if not over and not soon:
        post(["FW deadlines: nothing overdue, nothing due in the next 2 business hours."], True)  # Evelin wants every FW post to ping (2026-12-29)
        return 0
    lines = [f"FW deadlines: {len(over)} overdue, {len(soon)} due within 2 business hours"]
    lines += ["OVERDUE " + fw_ledger.fmt_task(t) for t in over]
    lines += ["Due soon " + fw_ledger.fmt_task(t) for t in soon]
    post(lines, True)                # anything overdue or due soon notifies her
    return 0


if IN_CI:
    # An error message can quote mail text; on the public log show only where it broke.
    import traceback

    def _quiet_hook(etype, value, tb):
        print("ERROR " + etype.__name__ + " at " + " > ".join(
            f"{f.name}:{f.lineno}" for f in traceback.extract_tb(tb)), file=sys.stderr)
    sys.excepthook = _quiet_hook


if __name__ == "__main__":
    name = "fw-irrigation-city-email-agent" + ("-overdue" if OVERDUE else "")
    with db.track(name):
        if OVERDUE:
            sys.exit(run_overdue())
        rc = run_mail()
        try:                                      # Surface watch: never fails the mail run
            alerts = fw_ledger.surface_alerts(write=not DRY_RUN)
            if alerts:
                post(["FW Surface watch: needs you"] + alerts, True)
            log(f"surface watch: {len(alerts)} alert(s)")
        except Exception as e:
            log(f"surface watch failed: {type(e).__name__}")
        sys.exit(rc)
