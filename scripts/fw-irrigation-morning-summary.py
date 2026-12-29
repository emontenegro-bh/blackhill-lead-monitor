#!/usr/bin/env python3
"""FW Irrigation Morning Summary: one Teams message every weekday morning.

Built in the cloud so it arrives whether or not any office computer is on. It
only reads (Aspire, mail, the shared job record) and posts one message. It
never sends or drafts email and never changes Aspire. Work that needs the
Aspire screens is not done here; it is only counted as waiting.

Sections, in order: inbox status, unverified time, drafts waiting to be sent,
past-due invoices, overdue tasks by agent. A section that fails says so in the
message, the rest still post, and the run exits non-zero so it is reported.

  python3 fw-irrigation-morning-summary.py             # post, once per day
  python3 fw-irrigation-morning-summary.py --force     # post even if already posted today
  python3 fw-irrigation-morning-summary.py --backup    # backup cron: not before the usual time
  python3 fw-irrigation-morning-summary.py --dry-run   # save the message privately, post nothing

This repo's Actions logs are public: the log carries counts only, never the
message or anything read from mail or Aspire.
"""
import contextlib
import importlib.util
import io
import os
import re
import signal
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db         # noqa: E402
import fw_ledger  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "fw-irrigation-morning-summary"
DRY_RUN = "--dry-run" in sys.argv
FORCE = "--force" in sys.argv
BACKUP = "--backup" in sys.argv
IN_CI = bool(os.environ.get("GITHUB_ACTIONS"))

STATE_KEY = "fw-morning-summary"
DRYRUN_KEY = "fw-morning-summary-dryrun"
CENTRAL = fw_ledger.CENTRAL
POST_TIME = (7, 30)            # Central; the backup cron never posts earlier
TIME_DAYS = 21                 # how far back unverified time is looked for
IRRIGATION_DIVISION = 15
UNFILED_KEEP_DAYS = 14         # an email never filed stays listed this long
MAX_LINES = 20                 # per list, to keep the card under the Teams limit


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def quietly(fn, *args):
    """Run tracker code with its output dropped: it can name jobs."""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args)


city = _load("fw_city_agent", "fw-irrigation-city-email-agent.py")   # City mail query + rules
tracker = quietly(_load, "fw_tracker", "fw-irrigation-tracker.py")   # Aspire, stages, mailboxes
signal.alarm(0)                                                      # its import arms a timeout
tracker.DRY_RUN = True                                               # build_rows must write nothing
mon, outbox = city.mon, city.outbox


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


_token = None


def graph_token():
    """App secret in CI. On the office Mac there is none, so a local run uses
    the signed-in token helper when it is there."""
    global _token
    if _token is None:
        local = os.path.expanduser("~/.claude/scripts/fw_graph_local.py")
        if not os.environ.get("MS_CLIENT_ID") and os.path.exists(local):
            spec = importlib.util.spec_from_file_location("fw_graph_local", local)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _token = mod.get_token()
        else:
            _token = mon.get_token()
    return _token


_api = None


def aspire():
    global _api
    if _api is None:
        _api = tracker.Aspire(tracker.load_config())
    return _api


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def md(d):
    return f"{d.month}/{d.day}"


def capped(lines):
    if len(lines) <= MAX_LINES:
        return lines
    return lines[:MAX_LINES] + [f"- and {len(lines) - MAX_LINES} more"]


def short(s, n=110):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 3].rstrip() + "..."


def where(job):
    job = job or {}
    if not job.get("opp_number"):
        return ""
    return f"#{job['opp_number']} {job.get('address') or ''}".strip()


def previous_weekday_post(now):
    d = now.astimezone(CENTRAL) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.replace(hour=POST_TIME[0], minute=POST_TIME[1], second=0, microsecond=0)


# --------------------------------------------------------------- inbox ---

def inbox_section(state, now):
    """"Handled" means the City Email Agent filed the email and every follow-up
    task it opened for it is closed. Returns (lines, count of unhandled,
    emails still unfiled, to check again next time)."""
    since = (parse_iso(state["last_summary"]) if state.get("last_summary")
             else previous_weekday_post(now))
    city.LOOKBACK_MINUTES = int((now - since).total_seconds() // 60) + 1
    msgs = [m for m in city.city_messages(graph_token())
            if parse_iso(m["receivedDateTime"]) >= since]

    pending = {u["ref"]: u for u in state.get("unfiled", [])
               if now - parse_iso(u["received"]) <= timedelta(days=UNFILED_KEEP_DAYS)}
    for m in msgs:
        ref = m.get("internetMessageId") or m["id"]
        pending[ref] = {"ref": ref, "received": m["receivedDateTime"], "subject": m.get("subject") or ""}
    unfiled = [pending[r] for r in db.filter_unprocessed(city.AGENT, list(pending))]
    unfiled.sort(key=lambda u: u["received"])

    by_email = {}
    for t in fw_ledger.open_tasks():
        if t.get("created_by") == city.AGENT:
            by_email.setdefault(t.get("source_ref") or f"task-{t['id']}", []).append(t)

    lines = []
    for u in unfiled:
        got = parse_iso(u["received"]).astimezone(CENTRAL)
        lines.append(f"- {short(u['subject'], 90)} ({md(got)}): not filed or reviewed yet")
    for tasks in by_email.values():
        job = next((where(t.get("fw_jobs")) for t in tasks if t.get("fw_jobs")), "")
        needs = "; ".join(f"{t['owner']}: {short(t['action'])}" for t in tasks)
        lines.append(f"- {job or 'No job matched'}: {needs}")

    count = f"{len(msgs)} new City email{'' if len(msgs) == 1 else 's'} since {md(since.astimezone(CENTRAL))}"
    if not lines:
        return [f"Inbox: up to date ({count}, all handled)"], 0, unfiled
    return [f"Inbox: NOT up to date ({count})"] + capped(lines), len(lines), unfiled


# ---------------------------------------------------------------- time ---

def time_section(now):
    """Dates with irrigation-division time that has not been verified."""
    api = aspire()
    today = now.astimezone(CENTRAL).date()
    times, start = [], today - timedelta(days=TIME_DAYS)
    while start <= today:                         # a week at a time, to stay under any row cap
        end = min(start + timedelta(days=7), today + timedelta(days=1))
        times += api.get("WorkTicketTimes",
                         f"StartTime ge {start}T00:00:00Z and StartTime lt {end}T00:00:00Z")
        start = end
    open_times = [t for t in times if (t.get("Hours") or 0) > 0 and not tracker.verified_time(t)]
    tickets = api.get_in("WorkTickets", "WorkTicketID",
                         [t["WorkTicketID"] for t in open_times], chunk=10)
    opps = api.get_in("Opportunities", "OpportunityID",
                      [t["OpportunityID"] for t in tickets], chunk=10)
    irrigation = {o["OpportunityID"] for o in opps if o.get("DivisionID") == IRRIGATION_DIVISION}
    ids = {t["WorkTicketID"] for t in tickets if t["OpportunityID"] in irrigation}
    # Aspire's ticket times are Central despite the "Z", so the date is used as is.
    dates = sorted({t["StartTime"][:10] for t in open_times if t["WorkTicketID"] in ids})
    if not dates:
        return ["All irrigation time verified"], 0
    return ["Time not verified: " + ", ".join(md(datetime.fromisoformat(d)) for d in dates)], len(dates)


# -------------------------------------------------------------- drafts ---

def is_fw_draft(msg, shared_inbox):
    """In the irrigation mailbox every real draft is FW work. In the owner's
    mailbox it must look like one of the FW emails."""
    subject = (msg.get("subject") or "").strip()
    to = {((r.get("emailAddress") or {}).get("address") or "").lower()
          for r in (msg.get("toRecipients") or []) + (msg.get("ccRecipients") or [])}
    if shared_inbox:
        return bool(subject or to)
    if any(a.endswith(tracker.CITY_DOMAIN) for a in to):
        return True
    bare = re.sub(r"^((re|fw|fwd)\s*:\s*)+", "", subject, flags=re.I).lower()
    keys = (tracker.INVOICE_SUBJECT_KEY, tracker.PASTDUE_SUBJECT_KEY, tracker.SCHEDULE_SUBJECT.lower())
    if (bare.startswith(("completed:", "proposal:", "proposals:", "fw irrigation"))
            or any(k in bare for k in keys)
            or (bare.startswith("proposal for your review") and re.search(r"\bfw\b", bare))):
        return True
    # To the ops manager or billing: only when the subject is about this work,
    # so unrelated internal mail is not reported as FW.
    internal = {a.lower() for a in tracker.SCHEDULE_TO + tracker.INVOICE_TO}
    return bool(to & internal and re.search(r"\bfw\b|irrigation|work order", bare))


def mailbox_drafts(box):
    path = (f"/users/{box}/mailFolders/drafts/messages"
            "?$select=id,subject,toRecipients,ccRecipients,createdDateTime&$top=100")
    out = []
    while path:
        status, page = tracker.graph_call(graph_token(), "GET", path)
        if page is None:
            raise RuntimeError(f"Graph drafts {status}")
        out += page.get("value", [])
        nxt = page.get("@odata.nextLink")
        path = nxt.split("/v1.0", 1)[1] if nxt else None
    return out


def drafts_section(now):
    """Returns (lines, count, first error other than a denial or None)."""
    found, unread, error = [], [], None
    boxes = (("Evelin's", tracker.DRAFT_MAILBOX, False),
             ("irrigation inbox", tracker.COMPLETION_MAILBOX, True))
    for label, box, shared in boxes:
        try:
            found += [(m, label) for m in mailbox_drafts(box) if is_fw_draft(m, shared)]
        except Exception as e:
            unread.append(f"could not read {label} drafts")
            if not re.search(r"\b(401|403)\b", str(e)):
                error = error or e
    found.sort(key=lambda x: x[0].get("createdDateTime") or "")
    lines = []
    for m, label in found:
        age = now - parse_iso(m["createdDateTime"])
        old = age > timedelta(hours=24)
        howold = f"{age.days}d old" if age.days else f"{int(age.total_seconds() // 3600)}h old"
        lines.append(f"- {short(m.get('subject') or '(no subject)', 90)}: {howold}, {label} drafts"
                     + (" (nudge: unsent over a day)" if old else ""))
    if lines:
        out = ["Drafts waiting for you to send:"] + capped(lines)
    else:
        out = [] if len(unread) == len(boxes) else ["Drafts waiting for you to send: none found"]
    return out + [f"Drafts: {u}" for u in unread], len(lines), error


# ------------------------------------------------------------ past due ---

def pastdue_section():
    due = tracker.pastdue_rows(quietly(tracker.build_rows, aspire()))
    if not due:
        return ["Past-due invoices: none"], 0
    due.sort(key=lambda r: -(r.get("Days Outstanding") or 0))
    lines = [f"- #{r['Opp #']} {r['Address']}: {r.get('Days Outstanding')} days outstanding" for r in due]
    return ["Past-due invoices:"] + capped(lines), len(due)


# --------------------------------------------------------------- tasks ---

def tasks_section():
    over = fw_ledger.overdue_tasks()
    lines = [] if over else ["Overdue tasks: none"]
    if over:
        lines.append(f"Overdue tasks: {len(over)}")
        by_owner = {}
        for t in over:
            by_owner.setdefault(t["owner"], []).append(t)
        for owner, tasks in by_owner.items():
            lines.append(f"{owner} ({len(tasks)}):")
            lines += capped([f"- {short(t['action'])}"
                             + (f" ({where(t.get('fw_jobs'))})" if where(t.get("fw_jobs")) else "")
                             + f", due {fw_ledger.fmt_due(t['due_at'])}" for t in tasks])
    waiting = sum(len(fw_ledger.open_tasks(o)) for o in ("estimates-proposals", "coordinator"))
    lines.append(f"Open tasks waiting for the Aspire session: {waiting}")
    return lines, len(over)


# ----------------------------------------------------------------- run ---

def archive_section(state, now):
    """Did the irrigation@ inbox sweep (mail older than 14 days to Archive, run
    by the FW monitor once a day) run since the last summary, and how many
    emails it moved. Read from the monitor's own run log."""
    mstate = db.load_state("fw-irrigation-monitor", {}) or {}
    hist = mstate.get("archive_log") or []
    since = (parse_iso(state["last_summary"]) if state.get("last_summary")
             else previous_weekday_post(now))
    recent = [h for h in hist if h.get("at") and parse_iso(h["at"]) > since]
    if recent:
        n = sum(h.get("count") or 0 for h in recent)
        return [f"Inbox archive: ran, {n} email{'' if n == 1 else 's'} older than 14 days moved to Archive"], True
    if hist:
        last = hist[-1]
        return [f"Inbox archive: did NOT run since {md(since.astimezone(CENTRAL))} "
                f"(last run {last.get('date')}, {last.get('count')} moved)"], False
    return ["Inbox archive: no run on record"], False


def build(state, now):
    """(message lines, sections that failed, unfiled emails or None)."""
    lines, failed, unfiled = [], [], None

    def fail(title, key, e):
        failed.append(key)
        lines.append(f"{title}: could not check ({type(e).__name__})")
        log(f"section {key}: could not check ({type(e).__name__})")

    try:
        out, n, unfiled = inbox_section(state, now)
        lines += out
        log(f"section inbox: {n} unhandled")
    except Exception as e:
        fail("Inbox", "inbox", e)
    try:
        out, ran = archive_section(state, now)
        lines += out
        log(f"section archive: {'ran' if ran else 'did not run'}")
    except Exception as e:
        fail("Inbox archive", "archive", e)
    try:
        out, n = time_section(now)
        lines += out
        log(f"section time: {n} unverified date(s)")
    except Exception as e:
        fail("Time verification", "time", e)
    try:
        out, n, err = drafts_section(now)
        lines += out
        log(f"section drafts: {n} waiting")
        if err:
            failed.append("drafts")
            log(f"section drafts: one mailbox could not be read ({type(err).__name__})")
    except Exception as e:
        fail("Drafts", "drafts", e)
    try:
        out, n = pastdue_section()
        lines += out
        log(f"section past-due: {n}")
    except Exception as e:
        fail("Past-due invoices", "past-due", e)
    try:
        out, n = tasks_section()
        lines += out
        log(f"section tasks: {n} overdue")
    except Exception as e:
        fail("Overdue tasks", "tasks", e)
    return lines, failed, unfiled


def skip_reason(state, now):
    """Why a real run should not post now, or None."""
    local = now.astimezone(CENTRAL)
    if FORCE:
        return None
    if local.weekday() >= 5:
        return "weekend"
    if state.get("posted_date") == local.date().isoformat():
        return "already posted today"
    if BACKUP and (local.hour, local.minute) < POST_TIME:
        return "backup run before the usual post time"
    return None


def main():
    now = datetime.now(timezone.utc)
    state = db.load_state(STATE_KEY, {}) or {}
    lines, failed, unfiled = build(state, now)
    text = "\n".join(lines)

    if DRY_RUN:
        db.save_state(DRYRUN_KEY, {"at": now.isoformat(), "lines": lines, "failed": failed})
        log(f"dry run: {len(lines)} line(s), {len(failed)} section(s) failed; "
            f"saved privately to Supabase state {DRYRUN_KEY}")
        return 1 if failed else 0

    if outbox.WEBHOOK:
        if not outbox.post(outbox.card(text, True)):
            raise RuntimeError("Teams did not accept the message")
    elif outbox.queue(text, True):               # local run: go through the outbox workflow
        raise RuntimeError("outbox dispatch failed")

    state["posted_date"] = now.astimezone(CENTRAL).date().isoformat()
    if unfiled is not None:                      # a failed inbox check is retried from the same point
        state["last_summary"] = now.isoformat()
        state["unfiled"] = unfiled
    db.save_state(STATE_KEY, state)
    log(f"posted {len(lines)} line(s), {len(failed)} section(s) failed")
    return 1 if failed else 0


if IN_CI:
    # An error message can quote mail or job text; on the public log show only where it broke.
    import traceback

    def _quiet_hook(etype, value, tb):
        print("ERROR " + etype.__name__ + " at " + " > ".join(
            f"{f.name}:{f.lineno}" for f in traceback.extract_tb(tb)), file=sys.stderr)
    sys.excepthook = _quiet_hook


if __name__ == "__main__":
    if not DRY_RUN:
        reason = skip_reason(db.load_state(STATE_KEY, {}) or {}, datetime.now(timezone.utc))
        if reason:                               # not tracked: a skip is not a delivery
            log(f"skipping: {reason}")
            sys.exit(0)
    with contextlib.nullcontext() if DRY_RUN else db.track(NAME):
        sys.exit(main())
