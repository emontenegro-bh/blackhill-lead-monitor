#!/usr/bin/env python3
"""FW Irrigation Completion & Billing Agent: drafts the billing follow-ups.

One of the FW irrigation agents (roster and deadlines in fw_ledger.py). Each
weekday run (Central time):

  1. Monday, once: a draft to billing listing every past-due FW invoice.
  2. Tuesday to Friday: a draft only for invoices that newly went past due and
     are on no past-due list already sent or waiting in Drafts.
  3. Reads billing's new replies on the past-due and ready-to-invoice threads,
     records each on its job, and asks the owner only for a question, anything
     unclear, or a job stuck two weeks or more.
  4. For a finished job over its PO by the tracker's REPRICE_TOLERANCE or more:
     one draft in the irrigation mailbox asking the City about a new PO.

It only creates drafts. It never sends mail and never changes Aspire.

  python3 fw-completion-billing-agent.py             # normal run
  python3 fw-completion-billing-agent.py --dry-run   # build only; write and post nothing

The repo and its Actions logs are public: this script prints counts and generic
status only. Job details go into Supabase and the drafts.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape, unescape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db         # noqa: E402
import fw_ledger  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "FW Irrigation Completion & Billing Agent"
AGENT = "completion-billing"
DRY_RUN = "--dry-run" in sys.argv
IN_CI = bool(os.environ.get("GITHUB_ACTIONS"))
STATE_KEY = "fw-billing-agent"
# The verified default model (the framework's model registry, scripts/models.py).
MODEL = os.environ.get("FW_BILLING_MODEL", "claude-sonnet-4-6")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
LOCAL_GRAPH = os.path.expanduser("~/.claude/scripts/fw_graph_local.py")

SENT_LOOKBACK_DAYS = 45       # past-due and ready-to-invoice lists already sent
REPLY_LOOKBACK_DAYS = 14
REPLY_FIRST_RUN_DAYS = 2      # first run: older replies were handled before this agent existed
STUCK_DAYS = 14
# Words that mean the City has already been asked about going over the PO.
ASKED_RE = re.compile(
    r"over (?:the |our )?(?:p\.?o\b|purchase order)|\b(?:new|revised) p\.?o\b"
    r"|\bp\.?o\.? (?:increase|revision|amendment)|exceed\w* the (?:p\.?o\b|purchase order)", re.I)
# Work order and PO numbers never go in the City heads-up.
NUMBERS_RE = re.compile(r"\s*\(?\b(?:WO|PO)\b\s*#?\s*[\d-]{4,}\)?|\s*\b\d{2}-\d{5,7}\b", re.I)


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tracker = _load("fw_tracker", "fw-irrigation-tracker.py")    # job rows + Graph helpers
outbox = _load("fw_outbox", "fw-teams-outbox.py")            # Teams card + post

# The City inbox is only used by the tracker to guess at POs and flag notes;
# neither may decide what gets billed here.
tracker.inbox_pos = lambda: ({}, {}, {}, {}, [])


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def quietly(fn, *args):
    """Run tracker code with its output dropped: it can name jobs."""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args)


def now_utc():
    return datetime.now(timezone.utc)


def stamp(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def when(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --------------------------------------------------------------- graph ---

def get_token():
    """CI uses the app secret. On the Mac that secret does not exist, so use
    the signed-in token cache when it is there."""
    if not IN_CI and os.path.exists(LOCAL_GRAPH):
        spec = importlib.util.spec_from_file_location("fw_graph_local", LOCAL_GRAPH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.get_token()
    return tracker.graph_token()


class Mail:
    def __init__(self):
        self.token = get_token()
        self.owner = tracker.INVOICE_MAILBOX              # billing drafts and replies
        self.irrigation = tracker.COMPLETION_MAILBOX      # City drafts
        self._cache = {}

    def get(self, path):
        if "/send" in path.lower():
            raise PermissionError("this agent never sends mail")
        _, page = tracker.graph_call(self.token, "GET", path)
        return page

    def delete_draft(self, mailbox, message_id):
        page = self.get(f"/users/{mailbox}/messages/{message_id}?$select=id,isDraft")
        if page and page.get("isDraft"):
            tracker.graph_call(self.token, "DELETE", f"/users/{mailbox}/messages/{message_id}")

    def messages(self, mailbox, folder, date_field, days):
        """Every message in a folder (None: the whole mailbox) since `days` ago,
        or the whole folder when date_field is None. $filter, never $search:
        $search ignores folders."""
        key = (mailbox, folder, date_field, days)
        if key in self._cache:
            return self._cache[key]
        base = f"/users/{mailbox}" + (f"/mailFolders/{folder}" if folder else "") + "/messages"
        q = ("$select=id,internetMessageId,conversationId,subject,body,uniqueBody,from,"
             "toRecipients,isDraft,sentDateTime,receivedDateTime&$top=50")
        if date_field:
            q += "&$filter=" + urllib.parse.quote(f"{date_field} ge {stamp(now_utc() - timedelta(days=days))}")
        path, out = f"{base}?{q}", []
        while path:
            page = self.get(path)
            if page is None:
                raise RuntimeError("mail folder not found")
            out += page.get("value", [])
            nxt = page.get("@odata.nextLink")
            path = nxt.split("/v1.0", 1)[1] if nxt else None
        self._cache[key] = out
        return out

    def create_draft(self, mailbox, subject, html, to, cc, must_contain):
        """Create a draft and read the body back: every job line must be there."""
        mid = tracker.create_draft(self.token, subject, html, to, cc, mailbox=mailbox)
        back = self.get(f"/users/{mailbox}/messages/{mid}?$select=id,isDraft,body,conversationId")
        text = plain(((back or {}).get("body") or {}).get("content"))
        missing = [s for s in must_contain if plain(escape(str(s))) not in text]
        if not back or not back.get("isDraft") or missing:
            raise RuntimeError(f"draft read-back failed ({len(missing)} line(s) missing)")
        self._cache.clear()
        return mid, back.get("conversationId")


def plain(markup):
    text = re.sub(r"<(style|head)\b.*?</\1>", " ", markup or "", flags=re.I | re.S)
    text = unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def addresses(msg):
    return {((r.get("emailAddress") or {}).get("address") or "").lower()
            for r in msg.get("toRecipients") or []}


def sender(msg):
    return (((msg.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()


def billing_addresses():
    extra = os.environ.get("FW_CARLOS_ADDRESSES", "").split(",")
    return {a.strip().lower() for a in list(tracker.INVOICE_TO) + extra if a.strip()}


def is_pastdue_subject(subject):
    return bool(re.search(r"past[- ]due", subject or "", re.I))


def is_list_subject(subject):
    return is_pastdue_subject(subject) or tracker.INVOICE_SUBJECT_KEY in (subject or "").lower()


def numbers_listed(html, numbers):
    """Which of `numbers` (invoice numbers) a list email names. In a table with
    an "Invoice #" column only that column counts: an Opp # or a street number
    can equal an invoice number."""
    rows = [[plain(c) for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", r, re.I | re.S)]
            for r in re.findall(r"<tr\b.*?</tr>", html or "", re.I | re.S)]
    col = next((i for r in rows for i, c in enumerate(r) if c.lower().startswith("invoice #")), None)
    text = plain(html) if col is None else " ; ".join(r[col] for r in rows if len(r) > col)
    return {n for n in numbers
            if re.search(rf"(?<![\w$,./-]){re.escape(n)}(?![\w/-]|[.,]\d)", text)}


# --------------------------------------------------------------- aspire ---

def load_aspire():
    """(api, rows, opps by id, all FW invoices)."""
    api = tracker.Aspire(tracker.load_config())
    rows = quietly(tracker.build_rows, api)
    opps = {o["OpportunityID"]: o for o in
            api.get("Opportunities", f"PropertyID eq {fw_ledger.FW_PROPERTY_ID}")}
    invoices = api.get("Invoices", f"PropertyID eq {fw_ledger.FW_PROPERTY_ID}")
    return api, rows, opps, invoices


def unpaid_invoices(invoices, opps, today):
    """Every FW invoice that was emailed and is past the tracker's terms with a
    balance: {invoice number: {...}}."""
    out, unsent = {}, 0
    for inv in invoices:
        if inv.get("InvoiceVoid") == "Y" or (inv.get("AmountRemaining") or 0) <= 0.005:
            continue
        date = tracker.day(inv.get("InvoiceDate"))
        if not date or (today - date).days <= tracker.INVOICE_DUE_DAYS:
            continue
        if inv.get("EmailStatus") != "Sent":
            unsent += 1
            continue
        linked = [opps[i["OpportunityID"]] for i in inv.get("InvoiceOpportunities") or []
                  if i.get("OpportunityID") in opps]
        if not linked:
            continue
        num = str(inv["InvoiceNumber"])
        out[num] = {"invoice": num, "opp": linked[0]["OpportunityNumber"],
                    "address": tracker.address_of(linked[0].get("OpportunityName")),
                    "amount": inv["AmountRemaining"], "date": date, "days": (today - date).days}
    return out, unsent


# ------------------------------------------------------------ past due ---

def pastdue_html(items):
    """First column is the Opp #, as the tracker's dedupe expects."""
    cell = "border:1px solid #000;padding:4px 10px"
    cols = ("Opp #", "Address", "Invoice #", "Invoice date", "Amount owed", "Days outstanding")
    head = "".join(f"<th style=\"{cell};text-align:left\">{h}</th>" for h in cols)
    body = "".join(
        "<tr>" + "".join(f"<td style=\"{cell}\">{escape(str(x))}</td>" for x in (
            i["opp"], i["address"], i["invoice"], f"{i['date']:%m/%d/%Y}",
            f"${i['amount']:,.2f}", i["days"])) + "</tr>"
        for i in items)
    return ("<html><body style=\"font-family:Arial,sans-serif;font-size:14px\">"
            "<p>Hi Carlos,</p>"
            "<p>Please follow up with the City on these past due Fort Worth irrigation invoices "
            f"(terms are {tracker.INVOICE_DUE_DAYS} days).</p>"
            "<p>Please let me know once you've followed up on these.</p>"
            f"<table style=\"border-collapse:collapse;border:1px solid #000\"><tr>{head}</tr>{body}</table>"
            "</body></html>")


def pastdue_duty(mail, due, state, now_central, report):
    monday = now_central.weekday() == 0
    today = now_central.date().isoformat()
    if monday and state.get("monday") == today:
        log("Past due: Monday list already handled today")
        return
    if not due:
        log("Past due: no invoices past due")
        if monday and not DRY_RUN:
            state["monday"] = today
        return
    ours = set(state.get("pastdue_drafts", []))
    # An unsent list the tracker drafted before this agent took over is ours too.
    ours |= {db.load_state("fw-pastdue-draft", {}).get("message_id")} - {None}
    drafts = [m for m in mail.messages(mail.owner, "drafts", None, 0)
              if is_pastdue_subject(m.get("subject"))]
    listed = set()
    for m in drafts:
        # Monday replaces the agent's own unsent drafts with one full list.
        if not (monday and m["id"] in ours):
            listed |= numbers_listed((m.get("body") or {}).get("content"), due)
    if not monday:
        for m in mail.messages(mail.owner, "sentitems", "sentDateTime", SENT_LOOKBACK_DAYS):
            if is_pastdue_subject(m.get("subject")) and addresses(m) & billing_addresses():
                listed |= numbers_listed((m.get("body") or {}).get("content"), due)
        listed |= set(state.get("drafted", {}))
    items = sorted((i for n, i in due.items() if n not in listed), key=lambda i: -i["days"])
    log(f"Past due: {len(due)} invoice(s) past due, {len(items)} to draft "
        f"({'Monday full list' if monday else 'new since the last list'})")
    if DRY_RUN:
        if items:
            pastdue_html(items)
        return
    if items:
        refs = [(i, f"pastdue:{i['invoice']}") for i in items]
        for i, ref in refs:
            open_task("past-due-draft", f"Draft the past-due follow-up for invoice {i['invoice']}",
                      job_id(i["opp"]), ref, report)
        subject = tracker.PASTDUE_SUBJECT
        mid, _ = mail.create_draft(mail.owner, subject, pastdue_html(items), tracker.INVOICE_TO, [],
                                   [i["invoice"] for i in items] + [i["address"] for i in items])
        if monday:
            for old in drafts:
                if old["id"] in ours:
                    mail.delete_draft(mail.owner, old["id"])
            ours = set()
        state["pastdue_drafts"] = sorted(ours | {mid})
        state.setdefault("drafted", {}).update({i["invoice"]: today for i in items})
    if monday:
        state["monday"] = today
    db.save_state(STATE_KEY, state)
    if items:
        for _, ref in refs:
            close_task(ref, "draft created", report)
        report["drafts"].append(f"past-due follow-up to Carlos ({len(items)} invoice(s))")


# ------------------------------------------------------------- over PO ---

def city_draft(address, over, greeting):
    address = NUMBERS_RE.sub("", address).strip(" ,-")
    line = f"{address} went over the PO by ${over:,.2f}. Do you need to issue a new PO?"
    html = ("<html><body style=\"font-family:Arial,sans-serif;font-size:14px\">"
            f"<p>Hello {escape(greeting)},</p><p>{escape(line)}</p></body></html>")
    return f"{address}: over the PO", html, line


def over_po_jobs(api, rows, state):
    """(finished jobs over the PO by the tolerance or more, count still waiting
    on time approval)."""
    ok = db.load_state(tracker.OVERAGE_OK_STATE, {})
    done = state.get("over_po", {})
    out, waiting = [], 0
    for r in rows:
        key = str(r.get("Opp #"))
        if (r["Stage"][:2] != "10" or not r.get("Opp #") or not r.get("_main_id") or not r.get("Estimate $")
                or not str(r.get("Contract Type")).startswith("Assessment")
                or "ON HOLD" in (r.get("Needs Attention") or "") or key in ok or key in done):
            continue
        try:
            contract = [t for t in api.get("WorkTickets", f"OpportunityID eq {r['_main_id']}")
                        if t.get("WorkTicketStatusName") != "Canceled"]
            if not contract or any(t.get("WorkTicketStatusName") != "Complete" for t in contract):
                continue
            billable = sum(t.get("TMOverrideAmount") or t.get("EarnedRevenue") or 0 for t in contract)
            over = round(billable - r["Estimate $"], 2)
            if over < tracker.REPRICE_TOLERANCE:
                continue
            ids = {t["WorkTicketID"] for t in contract + (r.get("_assess_t") or [])}
            entries = [tm for tm in tracker.CTX.get("times", []) if tm["WorkTicketID"] in ids
                       and str(tm.get("DistributedTime")).lower() != "true"]
            if not entries or not all(tm.get("AcceptedDateTime") for tm in entries):
                waiting += 1
                continue
            out.append({"key": key, "opp": r["Opp #"], "address": r["Address"], "over": over,
                        "done": r.get("Repair Done")})
        except Exception as e:                        # flag and continue
            log(f"Over PO: could not check one job: {type(e).__name__}")
    return out, waiting


def already_asked(mail, job):
    """A heads-up for this address already sent or drafted in irrigation@."""
    key = tracker.address_key(NUMBERS_RE.sub("", job["address"]))
    if not key:
        return False
    since = job.get("done")
    msgs = (mail.messages(mail.irrigation, "sentitems", "sentDateTime", SENT_LOOKBACK_DAYS)
            + mail.messages(mail.irrigation, "drafts", None, 0))
    for m in msgs:
        sent = m.get("sentDateTime")
        if since and sent and not m.get("isDraft") and when(sent).date() < since:
            continue
        new = (m.get("uniqueBody") or m.get("body") or {}).get("content")
        words = f"{m.get('subject') or ''} {plain(new)}"
        everything = f"{m.get('subject') or ''} {plain((m.get('body') or {}).get('content'))}"
        if ASKED_RE.search(words) and key in re.sub(r"[.#]", "", everything.lower()):
            return True
    return False


def over_po_duty(api, mail, rows, state, report):
    jobs, waiting = over_po_jobs(api, rows, state)
    log(f"Over PO: {len(jobs)} finished job(s) over by ${tracker.REPRICE_TOLERANCE:,.0f} or more, "
        f"{waiting} waiting on time approval")
    drafted = asked = failed = 0
    for job in jobs:
        try:
            ref = f"overpo:{job['key']}"
            if already_asked(mail, job):
                asked += 1
                if not DRY_RUN:
                    state.setdefault("over_po", {})[job["key"]] = {"at": now_utc().isoformat(),
                                                                   "found": "already asked"}
                    db.save_state(STATE_KEY, state)
                    close_task(ref, "already asked", report)
                continue
            to, greeting = tracker.city_contacts()
            subject, html, line = city_draft(job["address"], job["over"], greeting)
            if DRY_RUN:
                drafted += 1
                continue
            jid = job_id(job["opp"])
            open_task("over-po-draft", "Draft the over-PO heads-up to the City", jid, ref, report)
            mail.create_draft(mail.irrigation, subject, html, to, [mail.irrigation], [line])
            state.setdefault("over_po", {})[job["key"]] = {"at": now_utc().isoformat(), "found": "drafted"}
            db.save_state(STATE_KEY, state)
            close_task(ref, "draft created", report)
            drafted += 1
            report["drafts"].append(f"over-PO heads-up in irrigation@ for {job['address']}")
        except Exception as e:                        # flag and continue
            failed += 1
            log(f"Over PO: could not draft for one job: {type(e).__name__}")
    log(f"Over PO: {drafted} draft(s){' would be' if DRY_RUN else ''} created, {asked} already asked, "
        f"{failed} failed")
    report["failed"] += failed


# -------------------------------------------------------------- ledger ---

def job_id(opp_number):
    job = fw_ledger.job_by_opp(opp_number)
    return job["id"] if job else None


def open_task(kind, action, jid, ref, report):
    try:
        owner = fw_ledger.DEADLINES[kind][0]
        made = fw_ledger.add_task(owner, action, kind, jid, AGENT, ref)
        if made:
            fw_ledger.add_event(AGENT, "task-opened", action, jid, ref)
        return bool(made)
    except Exception as e:
        report["failed"] += 1
        log(f"could not open one task: {type(e).__name__}")
        return False


def close_task(ref, note, report):
    try:
        for t in fw_ledger.open_tasks():
            if t.get("source_ref") == ref and t.get("created_by") == AGENT:
                fw_ledger.close_task(t["id"], "done", note)
                fw_ledger.add_event(AGENT, "task-done", f"{t['action']} ({note})", t.get("job_id"), ref)
    except Exception as e:
        report["failed"] += 1
        log(f"could not close one task: {type(e).__name__}")


# ------------------------------------------------------------- replies ---

RULES = """You file a reply from the company's billing person about City of Fort Worth
irrigation invoices. You are given the reply text and the jobs on the list it answers.
Answer with JSON only:
{"class": "invoiced" | "paid" | "question" | "other",
 "jobs": [opp numbers the reply is about; [] if it is about all of them or you cannot tell],
 "summary": "one plain sentence saying what the reply says"}
"invoiced": the invoices were made or sent. A bare "Done", "Completed", "Sent" or
"Invoiced" (with or without a thank-you) is "invoiced": it answers the list. "paid": payment was received or is confirmed
scheduled. "question": anything asking for an answer, a decision, or something from the
reader. "other": everything else, including a problem, a delay, or an unclear reply.
If a reply both reports progress and asks something, it is "question"."""


def classify(text, jobs):
    payload = {"model": MODEL, "max_tokens": 400, "system": RULES,
               "messages": [{"role": "user", "content": json.dumps(
                   {"reply": text[:3000], "jobs": jobs}, default=str)}]}
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(),
        headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        out = json.loads(r.read().decode())
    text = "".join(b.get("text", "") for b in out.get("content", []))
    res = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    if res.get("class") not in ("invoiced", "paid", "question", "other"):
        res["class"] = "other"
    return res


def jobs_listed(html, by_opp):
    return [{"opp": int(o), "address": by_opp[o]} for o in sorted(tracker.opps_in_invoice_list(html))
            if o in by_opp]


def sent_lists(mail):
    return [m for m in mail.messages(mail.owner, "sentitems", "sentDateTime", SENT_LOOKBACK_DAYS)
            if is_list_subject(m.get("subject")) and addresses(m) & billing_addresses()]


def sent_invoice_opps(invoices, opps):
    """Opp numbers with at least one non-void invoice Aspire shows as emailed."""
    out = set()
    for inv in invoices:
        if inv.get("InvoiceVoid") == "Y" or inv.get("EmailStatus") != "Sent":
            continue
        for link in inv.get("InvoiceOpportunities") or []:
            if link.get("OpportunityID") in opps:
                out.add(int(opps[link["OpportunityID"]]["OpportunityNumber"]))
    return out


def replies_duty(mail, by_opp, state, report, invoices=(), opps=None):
    sent = sent_lists(mail)
    drafts = [m for m in mail.messages(mail.owner, "drafts", None, 0) if is_list_subject(m.get("subject"))]
    threads = {}
    for m in drafts + sent:
        threads.setdefault(m.get("conversationId"), []).extend(
            jobs_listed((m.get("body") or {}).get("content"), by_opp))
    inbox = mail.messages(mail.owner, None, "receivedDateTime", REPLY_LOOKBACK_DAYS)
    done = list(state.get("replies_done", []))
    new = [m for m in inbox if not m.get("isDraft") and sender(m) in billing_addresses()
           and (m.get("conversationId") in threads or is_list_subject(m.get("subject")))
           and (m.get("internetMessageId") or m["id"]) not in done]
    new.sort(key=lambda m: m.get("receivedDateTime") or "")
    start = state.get("replies_from") or stamp(now_utc() - timedelta(days=REPLY_FIRST_RUN_DAYS))
    new = [m for m in new if when(m["receivedDateTime"]) >= when(start)]
    if not DRY_RUN and "replies_from" not in state:
        state["replies_from"] = start
        db.save_state(STATE_KEY, state)
    log(f"Replies: {len(new)} new billing reply(ies)")
    counts, failed = {}, 0
    for m in new:
        ref = m.get("internetMessageId") or m["id"]
        jobs = threads.get(m.get("conversationId")) or \
            jobs_listed((m.get("body") or {}).get("content"), by_opp)
        jobs = list({j["opp"]: j for j in jobs}.values())
        if not ANTHROPIC_KEY:
            if DRY_RUN:
                counts["unclassified (no API key here)"] = counts.get("unclassified (no API key here)", 0) + 1
                continue
            raise RuntimeError("ANTHROPIC_API_KEY not set")
        try:
            text = plain((m.get("uniqueBody") or m.get("body") or {}).get("content"))
            res = classify(text, jobs)
            cls = res["class"]
            counts[cls] = counts.get(cls, 0) + 1
            if DRY_RUN:
                continue
            about = [j for j in jobs if j["opp"] in (res.get("jobs") or [])] or jobs
            summary = f"Carlos replied ({cls}): {res.get('summary') or ''}".strip()
            ids = [job_id(j["opp"]) for j in about] or [None]
            for jid in ids:
                fw_ledger.add_event(AGENT, f"carlos-{cls}", summary, jid, ref)
            if cls == "invoiced" and opps:
                # Evelin, 2026-12-30: when Carlos says done, check Aspire and
                # bring it to her only if an invoice is missing or unsent.
                sent = sent_invoice_opps(invoices, opps)
                missing = [j for j in about if j["opp"] not in sent]
                if missing and open_task(
                        "decide-carlos-reply",
                        "Carlos said done, but Aspire shows no sent invoice for "
                        + ", ".join(f"#{j['opp']}" for j in missing), ids[0], ref, report):
                    report["needs"].append(
                        "Carlos said done, but no sent invoice in Aspire for "
                        + ", ".join(f"#{j['opp']} {j['address']}" for j in missing))
            elif cls in ("question", "other"):
                if open_task("decide-carlos-reply", f"Answer Carlos: {res.get('summary') or 'see his reply'}",
                             ids[0], ref, report):
                    where = ", ".join(j["address"] for j in about[:5]) or "no job matched"
                    report["needs"].append(f"Carlos replied ({where}): {res.get('summary')}")
            done.append(ref)
            state["replies_done"] = done[-500:]
            db.save_state(STATE_KEY, state)
        except Exception as e:                        # flag and continue
            failed += 1
            log(f"Replies: could not file one reply: {type(e).__name__}")
    log("Replies: " + (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing to classify")
        + f", {failed} failed")
    report["failed"] += failed


def stuck_duty(mail, rows, due, state, report):
    """A job billing was told about two weeks or more ago that has not moved."""
    cutoff = now_utc() - timedelta(days=STUCK_DAYS)
    ready_open = {str(r["Opp #"]): r["Address"] for r in rows if r["Stage"][:2] == "10" and r.get("Opp #")}
    first = dict(state.get("first_listed", {}))
    for m in sent_lists(mail):
        html = (m.get("body") or {}).get("content")
        if is_pastdue_subject(m.get("subject")):
            keys = [f"invoice:{n}" for n in numbers_listed(html, due)]
        else:
            keys = [f"job:{o}" for o in tracker.opps_in_invoice_list(html) if o in ready_open]
        for k in keys:
            first[k] = min(first.get(k, m["sentDateTime"]), m["sentDateTime"])
    live = {f"invoice:{n}" for n in due} | {f"job:{o}" for o in ready_open}
    first = {k: v for k, v in first.items() if k in live}
    stuck = sorted(k for k, v in first.items() if when(v) <= cutoff)
    log(f"Stuck 2+ weeks: {len(stuck)}")
    if DRY_RUN:
        return
    state["first_listed"] = first
    for k in stuck:
        kind, num = k.split(":", 1)
        if kind == "invoice":
            opp, what = due[num]["opp"], f"{due[num]['address']}: invoice {num} still unpaid"
        else:
            opp, what = int(num), f"{ready_open[num]}: still not invoiced"
        since = f"{when(first[k]).astimezone(tracker.CENTRAL):%m/%d}"
        if open_task("decide-carlos-reply", f"Stuck with Carlos since {since}: {what}",
                     job_id(opp), f"stuck:{k}", report):
            report["needs"].append(f"Stuck since {since}: {what}")
    for t in fw_ledger.open_tasks():
        ref = t.get("source_ref") or ""
        if t.get("created_by") == AGENT and ref.startswith("stuck:") and ref[6:] not in live:
            close_task(ref, "no longer outstanding", report)
    db.save_state(STATE_KEY, state)


# ----------------------------------------------------------------- run ---

def post_teams(report):
    lines = []
    # One bullet per item, never a paragraph (Evelin, 2026-12-30).
    def bullet(s):
        return s if s.lstrip().startswith("-") else f"- {s}"
    if report["drafts"]:
        lines.append("FW Irrigation Completion & Billing Agent: ready for you in Drafts")
        lines += [bullet(d) for d in report["drafts"]]
    if report["needs"]:
        lines.append("FW Irrigation Completion & Billing Agent: needs you")
        lines += [bullet(n) for n in report["needs"]]
    if not lines:
        return
    text = "\n".join(lines)
    if outbox.WEBHOOK:
        if not outbox.post(outbox.card(text, True)):
            raise RuntimeError("Teams post was not accepted")
    else:                                    # local run: go through the outbox workflow
        quietly(outbox.queue, text, True)
    log("Teams message posted")


def run_agent(run):
    now_central = datetime.now(tracker.CENTRAL)
    if now_central.weekday() >= 5 and not DRY_RUN:
        log("Weekend; nothing to do")
        return 0
    api, rows, opps, invoices = load_aspire()
    if not DRY_RUN:
        log(f"{len(fw_ledger.sync_from_aspire(api))} FW jobs synced from Aspire")
    due, unsent = unpaid_invoices(invoices, opps, now_central.date())
    log(f"Aspire: {len(due)} past-due invoice(s), {unsent} old but never emailed")
    by_opp = {str(o["OpportunityNumber"]): tracker.address_of(o.get("OpportunityName"))
              for o in opps.values()}
    if run is not None:
        run.records = len(due)
    state = db.load_state(STATE_KEY, {})
    mail = Mail()
    report = {"drafts": [], "needs": [], "failed": 0}

    broken = []
    for name, duty in (
            ("past due", lambda: pastdue_duty(mail, due, state, now_central, report)),
            ("replies", lambda: replies_duty(mail, by_opp, state, report, invoices, opps)),
            ("stuck jobs", lambda: stuck_duty(mail, rows, due, state, report)),
            ("over PO", lambda: over_po_duty(api, mail, rows, state, report))):
        try:
            duty()
        except Exception as e:                        # one duty never stops the rest
            broken.append(name)
            log(f"{name} failed: {type(e).__name__}")
            if not IN_CI:
                log(f"  {e}")
    if not DRY_RUN:
        post_teams(report)
    else:
        log("Dry run: nothing written, nothing posted")
    if broken or report["failed"]:
        raise RuntimeError(f"{len(broken)} duty(ies) failed, {report['failed']} item(s) failed")
    return 0


if IN_CI:
    # An error message can quote job details; on the public log show only where it broke.
    import traceback

    def _quiet_hook(etype, value, tb):
        print("ERROR " + etype.__name__ + " at " + " > ".join(
            f"{f.name}:{f.lineno}" for f in traceback.extract_tb(tb)), file=sys.stderr)
    sys.excepthook = _quiet_hook


if __name__ == "__main__":
    if DRY_RUN:
        sys.exit(run_agent(None))
    with db.track(NAME) as run:
        sys.exit(run_agent(run))
