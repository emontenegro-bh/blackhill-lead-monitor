#!/usr/bin/env python3
"""Shared job record for the FW irrigation agents (tables in db/fw-ledger.sql).

Each FW agent owns its own tasks. They hand work to each other here: an agent
that finishes a step closes its task and opens the next one for the agent (or
person) who owns the next step, with a deadline taken from DEADLINES. Nothing
is handed over in chat or memory, so two agents cannot each think the other
did it, and nothing gets done twice.

  python3 fw_ledger.py sync               # mirror FW opportunities from Aspire into fw_jobs
  python3 fw_ledger.py open [owner]       # open tasks, soonest deadline first
  python3 fw_ledger.py overdue            # open tasks past their deadline
  python3 fw_ledger.py job <opp#>         # one job: row, open tasks, recent events
  python3 fw_ledger.py add <owner> <opp#|-> "<action>" [--kind K] [--by NAME]
  python3 fw_ledger.py done <task id> [--note "..."] [--by NAME]
  python3 fw_ledger.py reply-briefs       # City emails waiting for a reply draft, as JSON
  python3 fw_ledger.py heartbeat start|done  # Surface run check-in (watched by surface_alerts)

Deadlines count business hours only: Monday to Friday, 8am to 5pm Central,
skipping the closure days held in the Supabase state key fw-closed-days
({"dates": ["YYYY-MM-DD", ...]}), so a City email that lands during a
closure week is due when the office reopens, not overdue on arrival.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    CENTRAL = ZoneInfo("America/Chicago")
except Exception:                                    # pragma: no cover
    CENTRAL = timezone(timedelta(hours=-6))

FW_PROPERTY_ID = 1096
DAY_START, DAY_END = 8, 17                           # business hours, Central

# ----------------------------------------------------------------- roster ---
#
# Who owns what, and how long they have. Hours are BUSINESS hours from the
# moment the task is created. One table so every agent, and the overdue
# report, agree on the same clock.

AGENTS = {
    "city-mail":   "FW Irrigation City Email Agent: reads every City email in irrigation@, files it on the job, recommends what to do",
    # One agent for estimate -> proposal -> PO: they are back-to-back steps on
    # the same job in the same Aspire screens, so a handoff between two agents
    # only added a place for work to stall (owner, 2026-12-28).
    "estimates-proposals": "FW Irrigation Estimates & Proposals Agent: change order from the technician's parts, "
                           "the City proposal draft (after checking Sent), and PO entry",
    "scheduling":  "FW Irrigation Scheduling Agent: keeps the ops manager's scheduling draft current",
    "completion-billing": "FW Irrigation Completion & Billing Agent: past-due list and over-PO heads-up "
                          "drafts, and reads the billing replies; also owns completion emails, the "
                          "pre-invoice check and the ready-to-invoice list",
    "coordinator": "Runs the Aspire screens for the other agents; posts the Teams summary",
}

DEADLINES = {
    # kind:               (owner,             business hours)
    "report-city-email":  ("city-mail",          1),   # every City email filed + recommendation
    "decide-city-email":  ("evelin",             4),   # her call on that recommendation
    # Deadlines are alarms, not waits: the agent does the work as soon as it
    # runs. Hours count business hours only, so they cover the gap until the
    # next Aspire session (the morning login run or a live session).
    "enter-po":           ("estimates-proposals", 1),  # after the City's PO email
    "draft-proposal":     ("estimates-proposals", 1),  # after the change order is won (same pass)
    "build-change-order": ("estimates-proposals", 2),  # after the technician's parts are in his notes
    "schedule-draft":     ("scheduling",         1),   # owner 2026-12-28: 4 hours was too long
    "schedule-emergency": ("scheduling",         1),
    "completion-email":   ("completion-billing", 8),
    "pre-invoice-check":  ("completion-billing", 8),
    "past-due-draft":     ("completion-billing", 1),  # an invoice crossed the past-due line
    "over-po-draft":      ("completion-billing", 2),  # a finished job is over its PO
    "decide-carlos-reply": ("evelin",            4),  # a billing question, or a job stuck 2+ weeks
    "aspire-ui":          ("coordinator",        4),
    "send-draft":         ("evelin",             4),   # a draft is waiting in her Drafts
    "draft-city-reply":   ("coordinator",        2),   # routine answer to a City email, draft only
    "other":              (None,                 8),
}

REPLY_KIND = "draft-city-reply"
# fw_tasks has no kind column, so a reply task carries its kind in "note".
# Closing the task replaces the note, which is fine: only open ones are listed.


# ------------------------------------------------------------ deadlines ---

_closed_cache = None


def closed_days():
    global _closed_cache
    if _closed_cache is None:
        try:
            _closed_cache = set(db.load_state("fw-closed-days", {}).get("dates", []))
        except Exception:
            _closed_cache = set()
    return _closed_cache


def _open_day(d):
    return d.weekday() < 5 and d.isoformat() not in closed_days()


def add_business_hours(start, hours):
    """start (aware datetime) + `hours` of Mon-Fri 8-5 Central, skipping closures."""
    t = start.astimezone(CENTRAL)
    left = timedelta(hours=hours)
    while True:
        if not _open_day(t.date()) or t.hour >= DAY_END:
            t = (t + timedelta(days=1)).replace(hour=DAY_START, minute=0, second=0, microsecond=0)
            continue
        if t.hour < DAY_START:
            t = t.replace(hour=DAY_START, minute=0, second=0, microsecond=0)
        end_of_day = t.replace(hour=DAY_END, minute=0, second=0, microsecond=0)
        if t + left <= end_of_day:
            return (t + left).astimezone(timezone.utc)
        left -= end_of_day - t
        t = end_of_day


def due_for(kind, start=None):
    hours = DEADLINES.get(kind, DEADLINES["other"])[1]
    return add_business_hours(start or datetime.now(timezone.utc), hours)


# ------------------------------------------------------------------ jobs ---

def _now():
    return datetime.now(timezone.utc).isoformat()


def job_by_opp(opp_number):
    rows = db._request("GET", f"fw_jobs?opp_number=eq.{int(opp_number)}&select=*")
    return rows[0] if rows else None


def jobs_by_wo(work_order):
    return db._request("GET", f"fw_jobs?work_order=eq.{db._q(work_order)}&select=*&order=opp_number.desc") or []


def active_jobs():
    return db._request("GET", "fw_jobs?status=eq.active&select=*&order=opp_number.desc&limit=1000") or []


def upsert_jobs(rows):
    if rows:
        db._request("POST", "fw_jobs?on_conflict=opp_number", body=rows,
                    prefer="resolution=merge-duplicates,return=minimal")


def _strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s.replace("&nbsp;", " ").replace("&amp;", "&")).strip()


def address_of(opp_name):
    return (opp_name or "").split(" - ", 1)[-1].strip()


def sync_from_aspire(api=None, days=180, write=True):
    """Mirror FW opportunities into fw_jobs. Aspire stays the source of truth
    for status and PO; this only keeps the record current so agents can
    match an email to a job without each calling Aspire."""
    if api is None:
        import fw_opportunity
        api = fw_opportunity.Aspire()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z")
    opps = api.get("Opportunities", f"PropertyID eq {FW_PROPERTY_ID} and CreatedDateTime ge {since}")
    rows = []
    for o in opps:
        name = o.get("OpportunityName") or ""
        if not name.lower().startswith("fw "):
            continue
        status_name = o.get("OpportunityStatusName") or ""
        wo = re.search(r"\b(\d{2}-\d{5,6})\b", _strip_html(o.get("ProposalDescription1")))
        rows.append({
            "opp_number": o["OpportunityNumber"],
            "address": address_of(name),
            "work_order": wo.group(1) if wo else None,
            "po": (o.get("CustomerPONum") or None),
            "emergency": bool(re.search(r"\b(EMG|EMERGENCY|EXPEDITE)", name, re.I)),
            "status": ("canceled" if status_name in ("Lost", "Canceled", "Cancelled") else
                       "closed" if o.get("CompleteDate") and o.get("InvoicedDate") else "active"),
            "facts": {"aspire_status": status_name, "opportunity_id": o["OpportunityID"],
                      "created": (o.get("CreatedDateTime") or "")[:10]},
            "updated_at": _now(),
        })
    if write:
        upsert_jobs(rows)
    return rows


# ----------------------------------------------------------------- tasks ---

def add_task(owner, action, kind="other", job_id=None, created_by="manual",
             source_ref=None, note=None, start=None):
    """Open a task. Idempotent on (source_ref, owner, action) when source_ref
    is given, so a re-run over the same email does not open it twice."""
    if kind == REPLY_KIND and note is None:
        note = REPLY_KIND
    row = {"job_id": job_id, "owner": owner or DEADLINES.get(kind, (None,))[0] or "evelin",
           "action": action, "due_at": due_for(kind, start).isoformat(),
           "created_by": created_by, "source_ref": source_ref, "note": note}
    prefer = "return=representation"
    path = "fw_tasks"
    if source_ref:
        path += "?on_conflict=source_ref,owner,action"
        prefer = "resolution=ignore-duplicates,return=representation"
    rows = db._request("POST", path, body=row, prefer=prefer)
    return rows[0] if rows else None


def close_task(task_id, status="done", note=None):
    body = {"status": status, "done_at": _now()}
    if note:
        body["note"] = note
    db._request("PATCH", f"fw_tasks?id=eq.{int(task_id)}", body=body, prefer="return=minimal")


def open_tasks(owner=None):
    q = "fw_tasks?status=eq.open&select=*,fw_jobs(opp_number,address)&order=due_at.asc&limit=1000"
    if owner:
        q += f"&owner=eq.{db._q(owner)}"
    return db._request("GET", q) or []


def overdue_tasks():
    now = db._q(_now())
    return db._request(
        "GET", f"fw_tasks?status=eq.open&due_at=lt.{now}"
               "&select=*,fw_jobs(opp_number,address)&order=due_at.asc&limit=1000") or []


def reply_briefs():
    """Open reply tasks, each with what is needed to draft the answer: the City
    email it came from, what to say, and the job."""
    tasks = db._request(
        "GET", f"fw_tasks?status=eq.open&note=eq.{db._q(REPLY_KIND)}"
               "&select=*,fw_jobs(opp_number,address,work_order,po,facts)&order=due_at.asc&limit=1000") or []
    briefs = []
    for t in tasks:
        payload = {}
        if t.get("source_ref"):                      # the email's internetMessageId
            rows = db._request(
                "GET", f"fw_events?ref=eq.{db._q(t['source_ref'])}&agent=eq.city-mail"
                       "&select=payload&order=at.desc&limit=1") or []
            payload = (rows[0].get("payload") or {}) if rows else {}
        job = t.get("fw_jobs") or {}
        briefs.append({
            "task_id": t["id"], "due_at": t["due_at"], "action": t["action"],
            "job": {"opp_number": job.get("opp_number"), "address": job.get("address"),
                    "work_order": job.get("work_order"), "po": job.get("po"),
                    "opportunity_id": (job.get("facts") or {}).get("opportunity_id")} if job else None,
            "mailbox": "irrigation",
            "graph_id": payload.get("graph_id"),
            "conversation_id": payload.get("conversation_id"),
            "received": payload.get("received"),
            "sender": payload.get("sender"),
            "subject": payload.get("subject"),
            "city_text": payload.get("city_text"),
            "web_link": payload.get("web_link"),
        })
    return briefs


# ---------------------------------------------------------------- events ---

def add_event(agent, kind, summary, job_id=None, ref=None, payload=None):
    db._request("POST", "fw_events", body={
        "job_id": job_id, "agent": agent, "kind": kind, "summary": summary,
        "ref": ref, "payload": payload or {}}, prefer="return=minimal")


def recent_events(job_id, limit=10):
    return db._request(
        "GET", f"fw_events?job_id=eq.{int(job_id)}&select=at,agent,kind,summary"
               f"&order=at.desc&limit={int(limit)}") or []


# ------------------------------------------------------------------- CLI ---

def fmt_due(iso):
    d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(CENTRAL)
    return d.strftime("%a %m/%d %-I:%M%p").replace("AM", "am").replace("PM", "pm")


def fmt_task(t):
    j = t.get("fw_jobs") or {}
    where = f"#{j['opp_number']} {j.get('address') or ''}".strip() if j.get("opp_number") else ""
    return f"[{t['id']}] {t['owner']}: {t['action']}{(' (' + where + ')') if where else ''}, due {fmt_due(t['due_at'])}"



# ------------------------------------------------------------ surface watch ---
# The always-on Surface does the Aspire screen work at fixed times. Its launcher
# writes "start" and the run writes "done" to SURFACE_STATE. surface_alerts()
# runs in the cloud (City Email Agent, every 15 min) and returns one line per
# problem, each raised once: a scheduled run that never started (machine off or
# asleep), a run started 90+ minutes ago that never finished (window frozen or
# waiting for an answer), and a new request left unfinished 3+ business hours.
SURFACE_STATE = "fw-surface-heartbeat"
SURFACE_WATCH_STATE = "fw-surface-watch"
SURFACE_SLOTS = [(7, 0), (10, 0), (13, 0), (15, 30)]   # Task Scheduler times, Central


SURFACE_JOBS = "creates opportunities, enters POs, builds change orders and proposals"


def next_surface_run(now=None):
    """The next scheduled Surface run as "Today 1:00 PM", "Tomorrow 7:00 AM" or
    "Monday 7:00 AM". Task Scheduler fires on every weekday, so only weekends
    are skipped."""
    c = (now or datetime.now(timezone.utc)).astimezone(CENTRAL)
    for days in range(8):
        d = c.date() + timedelta(days=days)
        if d.weekday() >= 5:
            continue
        for h, m in SURFACE_SLOTS:
            slot = datetime(d.year, d.month, d.day, h, m, tzinfo=CENTRAL)
            if slot > c:
                when = slot.strftime("%I:%M %p").lstrip("0")
                day = "Today" if days == 0 else "Tomorrow" if days == 1 else slot.strftime("%A")
                return f"{day} {when}"
    return ""


def next_surface_line(now=None):
    return f"Next Surface run: {next_surface_run(now)} ({SURFACE_JOBS})"


def heartbeat(stage):
    s = db.load_state(SURFACE_STATE, {}) or {}
    s[stage] = _now()
    db.save_state(SURFACE_STATE, s)


def _ts(v):
    return datetime.fromisoformat(v) if v else None


def surface_alerts(now=None, write=True):
    now = now or datetime.now(timezone.utc)
    c = now.astimezone(CENTRAL)
    hb = db.load_state(SURFACE_STATE, {}) or {}
    watch = db.load_state(SURFACE_WATCH_STATE, {}) or {}
    sent = set(watch.get("sent", []))
    started, done = _ts(hb.get("start")), _ts(hb.get("done"))
    out = []
    if _open_day(c.date()):
        for h, m in SURFACE_SLOTS:
            slot = c.replace(hour=h, minute=m, second=0, microsecond=0)
            key = "miss:" + slot.isoformat()
            if (slot + timedelta(minutes=30) <= c < slot + timedelta(hours=3)
                    and (not started or started < slot - timedelta(minutes=2))
                    and key not in sent):
                out.append(f"The {slot.strftime('%I:%M %p').lstrip('0')} Surface run did not start. "
                           "Check the Surface is on and awake (remote desktop).")
                sent.add(key)
    if started and (not done or done < started) and now - started > timedelta(minutes=90):
        key = "hang:" + hb["start"]
        if key not in sent:
            out.append(f"The Surface run that started at "
                       f"{started.astimezone(CENTRAL).strftime('%I:%M %p').lstrip('0')} has not finished "
                       "after 90 minutes. Check the Claude window on the Surface: frozen (title says "
                       "Select: press Esc) or waiting for an answer.")
            sent.add(key)
    q = db.load_state("fw-opps-to-finish", {}) or {}
    q = q.get("opps", []) if isinstance(q, dict) else q
    for j in q:
        created = _ts(j.get("created_at"))
        if created and add_business_hours(created, 3) <= now:
            key = f"opp:{j.get('opp_no')}"
            if key not in sent:
                out.append(f"#{j.get('opp_no')} has waited 3+ business hours to be finished in Aspire.")
                sent.add(key)
    if out and write:
        watch["sent"] = sorted(sent)[-300:]
        db.save_state(SURFACE_WATCH_STATE, watch)
    return out


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync")
    p = sub.add_parser("heartbeat", help="Surface run check-in"); p.add_argument("stage", choices=["start", "done"])
    p = sub.add_parser("open"); p.add_argument("owner", nargs="?")
    sub.add_parser("overdue")
    p = sub.add_parser("job"); p.add_argument("opp", type=int)
    p = sub.add_parser("add")
    p.add_argument("owner"); p.add_argument("opp"); p.add_argument("action")
    p.add_argument("--kind", default="other"); p.add_argument("--by", default="manual")
    p = sub.add_parser("done")
    p.add_argument("id", type=int); p.add_argument("--note"); p.add_argument("--by", default="manual")
    sub.add_parser(
        "reply-briefs", help="City emails waiting for a reply draft, as JSON (local use only)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""Print the open draft-city-reply tasks as JSON. Local use only: it prints mail
content, so it refuses to run on GitHub Actions.

For each brief, queue a draft with fw-draft-outbox.py:
  mailbox             = brief "mailbox"
  mode                = "reply_all"
  reply_to_message_id = brief "graph_id"
  conversation_id     = brief "conversation_id"
  original_received   = brief "received"
  html_body           = the answer that "action" asks for

Nothing closes the task automatically. After queuing, check the job with
fw-draft-outbox.py --status <id>, then close the task (fw_ledger.close_task, or
the "done" command):
  done                    -> done <task_id> --note "reply drafted"
  skipped_already_replied -> done <task_id> --note "already replied"
  failed or still queued  -> leave the task open

A brief with no "graph_id" cannot be queued; answer it from the mailbox.""")
    a = ap.parse_args()

    if a.cmd == "heartbeat":
        heartbeat(a.stage); print("heartbeat", a.stage)
    elif a.cmd == "reply-briefs":
        if os.environ.get("GITHUB_ACTIONS"):
            sys.exit("reply-briefs prints mail content; it does not run on GitHub Actions")
        print(json.dumps(reply_briefs(), indent=1, default=str))
    elif a.cmd == "sync":
        print(f"{len(sync_from_aspire())} FW jobs synced")
    elif a.cmd == "open":
        for t in open_tasks(a.owner):
            print(fmt_task(t))
    elif a.cmd == "overdue":
        for t in overdue_tasks():
            print("OVERDUE " + fmt_task(t))
    elif a.cmd == "job":
        j = job_by_opp(a.opp)
        if not j:
            sys.exit(f"#{a.opp} is not in fw_jobs; run sync")
        print(json.dumps(j, indent=1, default=str))
        for t in db._request("GET", f"fw_tasks?job_id=eq.{j['id']}&status=eq.open&select=*"):
            print("task", fmt_task(t))
        for e in recent_events(j["id"]):
            print("event", e["at"][:16], e["agent"], e["kind"], e["summary"])
    elif a.cmd == "add":
        job = job_by_opp(a.opp) if a.opp != "-" else None
        t = add_task(a.owner, a.action, a.kind, job["id"] if job else None, created_by=a.by)
        add_event(a.by, "task-opened", f"{a.owner}: {a.action}", job["id"] if job else None)
        print("opened", fmt_task(t))
    elif a.cmd == "done":
        close_task(a.id, note=a.note)
        rows = db._request("GET", f"fw_tasks?id=eq.{a.id}&select=job_id,owner,action")
        if rows:
            add_event(a.by, "task-done", f"{rows[0]['owner']}: {rows[0]['action']}"
                      + (f" ({a.note})" if a.note else ""), rows[0]["job_id"])
        print("closed", a.id)


if __name__ == "__main__":
    main()
