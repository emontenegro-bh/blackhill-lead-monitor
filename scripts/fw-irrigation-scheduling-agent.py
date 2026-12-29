#!/usr/bin/env python3
"""FW Irrigation Scheduling Agent: keeps the ops manager's scheduling draft current.

One of the FW irrigation agents (roster and deadlines in fw_ledger.py). Each run:

  1. Finds the tickets that need scheduling: assessment tickets on Won jobs,
     and repair tickets whose opportunity has a PO set in Aspire. A PO seen only
     in an email or a description does not count here, because a return visit
     can pick up the original job's PO that way.
  2. Keeps one open "scheduling" task per ticket in the job ledger, and closes
     it once the ticket is scheduled or canceled.
  3. Creates or updates the scheduling draft through the tracker's own code, so
     there is one email format and one live draft. It never sends.
  4. Posts one short Teams message when tickets are newly added to the draft.

  python3 fw-irrigation-scheduling-agent.py             # normal run
  python3 fw-irrigation-scheduling-agent.py --dry-run   # compute only; results saved privately

The repo and its Actions logs are public: this script prints counts and generic
status only.
"""
import contextlib
import importlib.util
import io
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db         # noqa: E402
import fw_ledger  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = "scheduling"
DRY_RUN = "--dry-run" in sys.argv
IN_CI = bool(os.environ.get("GITHUB_ACTIONS"))
STATE_KEY = "fw-scheduling-agent"        # ticket ids on the draft as of the last run
DRYRUN_KEY = "fw-scheduling-dryrun"      # private: where a dry run leaves its results
CLOSED = ("Lost", "Canceled", "Cancelled")


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tracker = _load("fw_tracker", "fw-irrigation-tracker.py")    # job rows + the draft
outbox = _load("fw_outbox", "fw-teams-outbox.py")            # Teams card + post

# The tracker reads the City inbox only to guess at POs and flag notes. Neither
# may decide what gets scheduled here, so this agent does not read it at all.
tracker.inbox_pos = lambda: ({}, {}, {}, {}, [])


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def quietly(fn, *args):
    """Run tracker code with its output dropped: it can name jobs."""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args)


# ------------------------------------------------------------- tickets ---

def find_needed(api):
    """Returns (needed, held, opps, assess_lines, repair_lines).

    needed: {ticket id: {kind, number, opp_no, emergency}}, exactly the tickets
    listed on the draft. held: ticket ids of jobs the owner has parked."""
    rows = quietly(tracker.build_rows, api)
    opps = {o["OpportunityID"]: o for o in
            api.get("Opportunities", f"PropertyID eq {fw_ledger.FW_PROPERTY_ID}")}

    def won(oid):
        o = opps.get(oid) or {}
        return o.get("OpportunityStatusName") == "Won" and o.get("JobStatusName") not in CLOSED

    picked, info, held = [], {}, set()
    for r in rows:
        code = r["Stage"][:2]
        assess = [t for t in r.get("_assess_t") or [] if won(t["OpportunityID"])] \
            if code in ("01", "02") else []
        repairs = {}                                    # by PO on the ticket's own opp
        if code in ("06", "07", "08"):
            for t in r.get("_repair_t") or []:
                po = str((opps.get(t["OpportunityID"]) or {}).get("CustomerPONum") or "").strip()
                if po and won(t["OpportunityID"]):
                    repairs.setdefault(po, []).append(t)
        if "ON HOLD:" in (r.get("Needs Attention") or ""):
            held.update(t["WorkTicketID"] for k in ("_assess_t", "_repair_t") for t in r.get(k) or [])
            continue
        if assess:
            picked.append(dict(r, Stage=tracker.stage("01"), _assess_t=assess, _repair_t=[]))
        for po, ts in repairs.items():
            picked.append(dict(r, **{"Stage": tracker.stage("07"), "PO #": po,
                                     "_assess_t": [], "_repair_t": ts}))
        for kind, ts in [("assessment", assess)] + [("repair", ts) for ts in repairs.values()]:
            for t in ts:
                info[str(t["WorkTicketNumber"])] = {
                    "id": t["WorkTicketID"], "kind": kind, "number": t["WorkTicketNumber"],
                    "opp_no": r["_opp_no"], "emergency": bool(r.get("_emergency"))}

    # The tracker decides which of these are unscheduled (no visit, or a missed
    # one) and writes the lines; read the ticket numbers back off the lines.
    assess_lines, repair_lines, _ = quietly(tracker.schedule_lists, api, picked)
    needed = {}
    for line in assess_lines + repair_lines:
        t = info[re.search(r", WT (\d+)", line).group(1)]
        needed[t["id"]] = t
    return needed, held, opps, assess_lines, repair_lines


# -------------------------------------------------------------- ledger ---

def ticket_tasks():
    """Open scheduling tasks this agent owns, by ticket id."""
    out = {}
    for t in fw_ledger.open_tasks(AGENT):
        m = re.match(r"wt:(\d+)", t.get("source_ref") or "")
        if m:
            out[int(m.group(1))] = t
    return out


def closures(api, tasks, needed, held, opps):
    """[(task, status, note)] for tasks whose ticket no longer needs scheduling."""
    gone = [tid for tid in tasks if tid not in needed and tid not in held]
    if not gone:
        return []
    tickets = {t["WorkTicketID"]: t for t in api.get_in("WorkTickets", "WorkTicketID", gone)}
    dated = {v["WorkTicketID"] for v in api.get_in("WorkTicketVisits", "WorkTicketID", gone)
             if v.get("ScheduledDate")}
    out = []
    for tid in gone:
        t = tickets.get(tid)
        o = opps.get((t or {}).get("OpportunityID")) or {}
        if (not t or t.get("WorkTicketStatusName") == "Canceled"
                or o.get("OpportunityStatusName") in CLOSED or o.get("JobStatusName") in CLOSED):
            out.append((tasks[tid], "canceled", "canceled"))
        elif tid in dated:
            out.append((tasks[tid], "done", "scheduled"))
        elif t.get("WorkTicketStatusName") == "Complete":
            out.append((tasks[tid], "done", "completed"))
    return out


def open_task(tid, t):
    job = fw_ledger.job_by_opp(t["opp_no"])
    jid = job["id"] if job else None
    kind = "schedule-emergency" if t["emergency"] else "schedule-draft"
    action = f"Put the {t['kind']} on Aaron's scheduling draft (WT {t['number']})"
    ref = f"wt:{tid}"
    made = fw_ledger.add_task(AGENT, action, kind, jid, AGENT, ref)
    if not made:        # this ticket had a task before and needs scheduling again
        ref = f"wt:{tid}:{datetime.now(timezone.utc):%Y%m%d%H%M}"
        made = fw_ledger.add_task(AGENT, action, kind, jid, AGENT, ref)
    if made:
        fw_ledger.add_event(AGENT, "task-opened", action, jid, ref)
    return bool(made)


# --------------------------------------------------------------- draft ---

def draft_is_open(token):
    old = db.load_state(tracker.SCHEDULE_STATE, {}).get("message_id")
    if not old:
        return False
    status, msg = tracker.graph_call(
        token, "GET", f"/users/{tracker.DRAFT_MAILBOX}/messages/{old}?$select=id,isDraft")
    return status != 404 and bool(msg and msg.get("isDraft"))


def post_teams(text):
    if outbox.WEBHOOK:
        if not outbox.post(outbox.card(text, True)):
            raise RuntimeError("Teams post was not accepted")
    else:                                    # local run: go through the outbox workflow
        quietly(outbox.queue, text, True)


# ----------------------------------------------------------------- run ---

def run_agent(run):
    api = tracker.Aspire(tracker.load_config())
    if not DRY_RUN:
        log(f"{len(fw_ledger.sync_from_aspire(api))} FW jobs synced from Aspire")
    needed, held, opps, assess_lines, repair_lines = find_needed(api)
    urgent = sum(t["emergency"] for t in needed.values())
    log(f"Need scheduling: {len(assess_lines)} assessment(s), {len(repair_lines)} repair(s), "
        f"{urgent} emergency")
    if run is not None:
        run.records = len(needed)

    tasks = ticket_tasks()
    listed = set(db.load_state(STATE_KEY, {}).get("listed", []))
    new = [tid for tid in needed if tid not in listed]
    # The deadline is for getting the job onto Aaron's draft (1 business hour,
    # owner 2026-12-28), so a task opens only for a ticket not on the draft yet
    # and closes once the draft carries it. The draft keeps listing the ticket
    # until it has a visit.
    to_open = [tid for tid in new if tid not in tasks]
    to_close = closures(api, tasks, needed, held, opps)

    if DRY_RUN:
        subject, html = tracker.schedule_draft(assess_lines, repair_lines)
        db.save_state(DRYRUN_KEY, {
            "at": datetime.now(timezone.utc).isoformat(), "subject": subject, "html": html,
            "assessments": assess_lines, "repairs": repair_lines,
            "tasks_to_open": [needed[tid] for tid in to_open],
            "tasks_to_close": [{"id": t["id"], "status": s, "note": n} for t, s, n in to_close],
            "new_on_draft": len(new)})
        log(f"Dry run: would open {len(to_open)} task(s), close {len(to_close)}, "
            f"{len(new)} ticket(s) new to the draft")
        log(f"dry-run results saved privately to Supabase state {DRYRUN_KEY}")
        return 0

    failed = 0
    for tid in to_open:
        try:
            open_task(tid, needed[tid])
        except Exception as e:                        # flag and continue
            failed += 1
            log(f"could not open one task: {type(e).__name__}")
    for task, status, note in to_close:
        try:
            fw_ledger.close_task(task["id"], status, note)
            fw_ledger.add_event(AGENT, f"task-{status}", f"{task['action']} ({note})",
                                task.get("job_id"), task.get("source_ref"))
        except Exception as e:
            failed += 1
            log(f"could not close one task: {type(e).__name__}")
    log(f"Tasks: {len(to_open)} to open, {len(to_close)} to close, {failed} failed")

    if needed:
        token = tracker.graph_token()
        # A draft that was sent or deleted is only replaced when there is
        # something new, or every run would recreate the list just sent.
        if new or draft_is_open(token):
            subject, html = tracker.schedule_draft(assess_lines, repair_lines)
            quietly(tracker.upsert_schedule_draft, token, subject, html)
            log("Schedule draft is current")
            drafted = 0
            for tid, task in ticket_tasks().items():
                if tid in needed:
                    try:
                        fw_ledger.close_task(task["id"], "done", "on Aaron's draft")
                        fw_ledger.add_event(AGENT, "task-done", f"{task['action']} (on Aaron's draft)",
                                            task.get("job_id"), task.get("source_ref"))
                        drafted += 1
                    except Exception as e:
                        failed += 1
                        log(f"could not close one task: {type(e).__name__}")
            log(f"Tasks closed as drafted: {drafted}")
            if new:
                jobs = len({needed[tid]["opp_no"] for tid in new})
                rush = " Includes an emergency." if any(needed[tid]["emergency"] for tid in new) else ""
                post_teams(f"FW Irrigation Scheduling Agent: scheduling draft for Aaron updated: "
                           f"{jobs} new job(s).{rush} Ready to send in your Drafts.")
                log("Teams message posted")
        else:
            log("Nothing new since the last draft; none created")
    db.save_state(STATE_KEY, {"listed": sorted(needed),
                              "updated": datetime.now(timezone.utc).isoformat()})
    if failed:
        raise RuntimeError(f"{failed} ledger write(s) failed")
    return 0


if IN_CI:
    # An error message can quote job details; on the public log show only where it broke.
    import traceback

    def _quiet_hook(etype, value, tb):
        print("ERROR " + etype.__name__ + " at " + " > ".join(
            f"{f.name}:{f.lineno}" for f in traceback.extract_tb(tb)), file=sys.stderr)
    sys.excepthook = _quiet_hook


if __name__ == "__main__":
    with db.track("FW Irrigation Scheduling Agent") as run:
        sys.exit(run_agent(run))
