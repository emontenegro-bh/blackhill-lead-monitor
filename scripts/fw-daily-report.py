#!/usr/bin/env python3
"""FW irrigation daily report - Black Hill Landscaping.

One email to Evelin, Mon-Fri about 7:30am Central, that is a checklist of the
morning's FW irrigation work. EVERY step always gets a line:

  done     what it found, including "nothing found"
  blocked  the reason and how many days it has waited
  failed   the error text

A step that throws shows as failed and the rest still run (flag and continue).
Then three sections: Waiting on you, Needs a session, Waiting on others.

Read only. It never replies to the City, never edits Aspire, never drafts a
reply. The only thing it sends is this report, to Evelin.

Data comes from the tracker (build_rows, invoice_check), the monitor's Graph
helpers, Aspire, Supabase and, for one-line email summaries only, the Claude
API. Matching and the recommendations are deterministic; the City reply
playbook is section 5 of the fw-irrigation skill.

Usage:
  python3 fw-daily-report.py              # Run and email (7-8am Central guard)
  python3 fw-daily-report.py --force      # Skip the Central-hour/weekend/once-a-day guards
  python3 fw-daily-report.py --dry-run    # Build the report, print plain text, send nothing,
                                          # mark nothing processed, save no state
  --prev=YYYY-MM-DD  treat that date as the previous workday (testing)
  TRACKER_OUT_DIR=<dir> sets where the dry-run HTML is written (default /tmp).

In GitHub Actions the log is public, so there the dry run prints step statuses
and counts only; the full text goes to the HTML file and the email.
"""

import importlib.util
import json
import os
import re
import signal
import smtplib
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, date, time as dtime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from html import escape
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import db


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tracker = _load("fw_tracker", "fw-irrigation-tracker.py")
mon = _load("fw_monitor", "fw-irrigation-monitor.py")

# The tracker arms a 5 minute alarm on import; this report makes more calls.
signal.alarm(0)


def _timeout(signum, frame):
    print("TIMEOUT: report exceeded its time limit", flush=True)
    sys.exit(1)


signal.signal(signal.SIGALRM, _timeout)
signal.alarm(780)

CENTRAL = ZoneInfo("America/Chicago")
DRY_RUN = "--dry-run" in sys.argv
FORCE = "--force" in sys.argv
# --inbox-check: City-mail step only, every 3 hours after the morning report
# (10:30am, 1:30pm, 4:30pm Central weekdays; Evelin, 2026-12-02). Short email.
INBOX_CHECK = "--inbox-check" in sys.argv
IN_CI = bool(os.environ.get("GITHUB_ACTIONS"))

SCRIPT = "fw-daily-report"
STATE = "fw-daily-report"
TO = ["evelin@blackhilltx.com"]
IRRIGATION_BOX = mon.MAILBOX
EVELIN_BOX = "evelin@blackhilltx.com"
REPORT_HOURS = (7, 8)            # Central; 7:30am target, a late start still counts
CHECK_HOURS = (10, 13, 16)       # Central; inbox checks at 10:30, 1:30, 4:30
CHECK_STATE = "fw-inbox-check"
JON_CONTACT_ID = 2384
FW_PROPERTY = tracker.FW_PROPERTY_ID
DRIVE_TOLERANCE = 0.25           # hours a job's drive may differ from its Distributed Time
MAX_LINES = 14                   # detail lines per step before "+N more"
MODEL = os.environ.get("FW_REPORT_MODEL", "claude-sonnet-4-6")
FW_DRAFT_RE = re.compile(r"\bFW\b|fort worth|completed:|work order|irrigation|\bPO\b", re.I)

OK, BLOCKED, FAIL = "ok", "blocked", "fail"
ICON = {OK: "✅", BLOCKED: "⏸", FAIL: "❌"}


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


class Res:
    def __init__(self, status, summary, details=None):
        self.status, self.summary, self.details = status, summary, details or []


def cap(lines, n=MAX_LINES):
    return lines if len(lines) <= n else lines[:n] + [f"+{len(lines) - n} more"]


# --------------------------------------------------------------- helpers ---

def prev_workday(d):
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def naive(s):
    """Aspire stamps local wall-clock time with a Z. Read it as local."""
    return datetime.fromisoformat(s.replace("Z", "")) if s else None


def money(x):
    return f"${x:,.2f}"


def street(addr):
    return (addr or "").strip()


def ref(r):
    return f"Opp #{r['Opp #']}" if r.get("Opp #") else "no opp yet"


def job_label(r):
    return f"{ref(r)} {street(r.get('Address'))}".strip()


def pretty_when(dt_utc):
    return dt_utc.astimezone(CENTRAL).strftime("%a %m/%d %I:%M %p").replace(" 0", " ")


class Ctx:
    """Everything the steps share. Setup failures are kept as text so each
    step that needs the data shows its own failed line."""

    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.today = self.now.astimezone(CENTRAL).date()
        self.prev = prev_workday(self.today)
        # --prev=YYYY-MM-DD re-runs the previous-workday steps for another day (testing).
        for a in sys.argv:
            if a.startswith("--prev="):
                self.prev = date.fromisoformat(a.split("=", 1)[1])
        self.api = self.api_err = None
        self.rows = self.rows_err = None
        self._token = None
        self.state = {}
        self.last_run = None
        self.decisions = []         # waiting on you, from steps 3-6
        self.needs = []             # needs a session
        self.others = []            # waiting on others
        self.ready_now = []
        self.schedule_counts = None
        self.schedule_made = False

    def need_rows(self):
        if self.rows is None:
            raise RuntimeError(f"tracker data unavailable: {self.rows_err or self.api_err}")
        return self.rows

    def need_api(self):
        if self.api is None:
            raise RuntimeError(f"Aspire unavailable: {self.api_err}")
        return self.api

    def graph(self):
        if self._token is None:
            self._token = mon.get_token()
        return self._token

    def fw_tickets(self):
        """{WorkTicketID: (row, 'Assessment' | 'Repair', ticket)} for every FW job on the tracker."""
        out = {}
        for r in self.need_rows():
            for kind, key in (("Assessment", "_assess_t"), ("Repair", "_repair_t")):
                for t in r.get(key) or []:
                    out[t["WorkTicketID"]] = (r, kind, t)
        return out


# --------------------------------------------------------------- Graph ---

def graph_list(token, url, cap_n=300):
    out = []
    while url and len(out) < cap_n:
        page = mon.graph_get(token, url) or {}
        out += page.get("value", [])
        url = page.get("@odata.nextLink")
    return out


def folder_messages(token, box, folder, date_field, since_iso, select, cap_n=300):
    flt = urllib.parse.quote(f"{date_field} ge {since_iso}", safe="")
    url = (f"https://graph.microsoft.com/v1.0/users/{box}/mailFolders/{folder}/messages"
           f"?$filter={flt}&$select={select}&$top=50")
    return graph_list(token, url, cap_n)


def anthropic_key():
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(os.path.expanduser("~/.config/anthropic/config.json")) as f:
            return json.load(f).get("api_key", "").strip()
    except Exception:
        return ""


def one_liner(subject, top):
    """One short line on what the City is asking. Optional and fail-soft:
    matching and recommendations never depend on it."""
    key = anthropic_key()
    if not key:
        return ""
    prompt = ("Summarize this City of Fort Worth irrigation email in ONE short line (under 25 words) "
              "saying what they are asking or telling us. No greeting, no em dashes, no names.\n\n"
              f"Subject: {subject}\n\n{top[:1500]}")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({"model": MODEL, "max_tokens": 80,
                         "messages": [{"role": "user", "content": prompt}]}).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = json.loads(resp.read().decode())["content"][0]["text"]
        return " ".join(text.split()).replace("—", ",").replace("–", "-")
    except Exception as e:
        log(f"one-line summary skipped: {type(e).__name__}")
        return ""


# ------------------------------------------------------- step 1: tracker ---

def step_tracker(ctx):
    rows = ctx.need_rows()
    slot = f"{ctx.today:%Y-%m-%d}-06"
    hit = db._request("GET", f"processed_keys?script=eq.fw-irrigation-tracker&key=eq.{db._q(slot)}"
                             "&select=processed_at") or []
    open_n = sum(1 for r in rows if r["Stage"][:2] < "13")
    changed = [r for r in rows if r.get("Changed (24h)")]
    lines = [f"{tracker.job_ref(r)} {street(r['Address'])}: {r['Stage']}" for r in changed]
    summary = f"{len(rows)} jobs ({open_n} not yet paid), {len(changed)} changed in the last 24 hours"
    if ctx.today.weekday() < 5 and not hit:
        return Res(FAIL, f"The 6:45am slot ({slot}) has not run today. {summary}", cap(lines))
    if hit:
        at = datetime.fromisoformat(hit[0]["processed_at"].replace("Z", "+00:00"))
        summary = f"6:45am slot ran ({pretty_when(at)}). {summary}"
    return Res(OK, summary, cap(lines))


# --------------------------------------------- step 2: completion reports ---

def step_completions(ctx):
    rows = ctx.need_rows()
    state = db.load_state("fw-completion-drafts", {}) if db.is_configured() else {}
    queue = (db.load_state("fw-completion-pdf-queue", {"jobs": []}) if db.is_configured() else {}).get("jobs", [])
    processed = set(state.get("processed", []))
    pending = {int(k): v for k, v in (state.get("pending") or {}).items()}
    queued_wt = {str(j.get("work_ticket")) for j in queue}
    times = tracker.CTX.get("times", [])
    prev = ctx.prev

    # No "reopened" or "not marked complete" flags: Jon's mobile Complete only sets
    # ReviewedDateTime and the status stays open until the office approves his time,
    # so both checks fired on every finished job (Evelin, 2026-12-11).

    done, worked = [], []
    for r in rows:
        for t in r.get("_repair_t") or []:
            tid = t["WorkTicketID"]
            if t.get("WorkTicketStatusName") == "Complete" and t.get("CompleteDate") and tracker.day(t["CompleteDate"]) == prev:
                done.append((r, t))
            elif t.get("WorkTicketStatusName") not in ("Complete", "Canceled") and any(
                    tm["WorkTicketID"] == tid and (tm.get("Hours") or 0) > 0 and not tm.get("DistributedTime")
                    and tracker.day(tm.get("WorkTicketTimeDate")) == prev for tm in times):
                worked.append((r, t))
    lines, bad = [], 0
    for r, t in sorted(done, key=lambda x: x[1]["WorkTicketNumber"]):
        tid, wt = t["WorkTicketID"], str(t["WorkTicketNumber"])
        if wt in queued_wt:
            lines.append(f"WT #{wt} {street(r['Address'])}: draft created, PDF QUEUED for manual export")
            bad += 1
        elif tid in processed:
            lines.append(f"WT #{wt} {street(r['Address'])}: completion draft created, PDF attached (nothing queued)")
        elif tid in pending:
            since = datetime.fromisoformat(pending[tid]).date()
            lines.append(f"WT #{wt} {street(r['Address'])}: NOT drafted, no usable CompanyCam checklist "
                         f"({(ctx.today - since).days} days waiting)")
            bad += 1
        else:
            lines.append(f"WT #{wt} {street(r['Address'])}: NOT drafted yet")
            bad += 1
    for r, t in worked:
        lines.append(f"WT #{t['WorkTicketNumber']} {street(r['Address'])}: Jon logged time, ticket still open "
                     f"({t.get('WorkTicketStatusName')}), no completion email owed yet")
    if not done and not worked:
        return Res(OK, f"No repairs completed yesterday ({prev:%a %m/%d}).")
    summary = f"{len(done)} repair(s) completed {prev:%a %m/%d}"
    if bad:
        return Res(BLOCKED, f"{summary}; {bad} not fully reported", lines)
    return Res(OK, f"{summary}; every completion draft is created", lines)


# ------------------------------------------------------ step 3: City mail ---

QUESTION_RE = re.compile(r"\?|\b(eta|status|when will|can you|could you|please confirm|how much|what is the|"
                         r"fee|charge|invoice|update)\b", re.I)
NOT_EMERGENCY_RE = re.compile(r"\bnot (?:an? )?emergency\b|\bnon[- ]?emergency\b", re.I)
ROUTINE_RE = re.compile(r"\broutine\b|\brtn\b", re.I)
FEE_RE = re.compile(r"\b(fee|charge|\$150|\$100|price)\b", re.I)
ETA_RE = re.compile(r"\b(eta|when will|when can|status)\b", re.I)


def match_row(rows, wo, addr_text):
    """Aspire row for a City email: work order first, then house number + street."""
    if wo:
        hits = [r for r in rows if r.get("_wo") == wo and r.get("Opp #")]
        if hits:
            return max(hits, key=lambda r: r["Opp #"])
    k = tracker.addr_key(addr_text or "")
    if k:
        hits = [r for r in rows if r.get("Opp #") and tracker.addr_key((r.get("Address") or "").split(" / ")[0]) == k]
        if hits:
            return max(hits, key=lambda r: r["Opp #"])
    return None


def classify_city(subject, top):
    low = top.lower().replace("’", "'")
    kind = mon.classify(top)
    if kind == "quote":
        return "New request", "request"
    if kind == "po":
        return "PO", "po"
    hit_c = tracker.CANCEL_RE.search(subject) or tracker.CANCEL_RE.search(top)
    if hit_c and not tracker.CORRECTION_RE.search(top):
        return "Question", "cancel"
    if tracker.REVISE_RE.search(top) and not tracker.NO_REVISE_RE.search(top):
        return "Question", "revise"
    if NOT_EMERGENCY_RE.search(top) or QUESTION_RE.search(low):
        return "Question", "question"
    return "Other", "other"


def recommend(sub, row, subject, top, po, wo):
    """One line, following the City reply playbook (skill section 5).
    Recommendation only: this report never drafts or sends a reply."""
    stage = row["Stage"][:2] if row else None
    if sub == "request":
        emerg = tracker.EXPEDITE_RE.search(subject) or tracker.EXPEDITE_RE.search(top[:300])
        if emerg and ROUTINE_RE.search(subject + " " + top[:600]):
            return "Emergency vs routine is unclear: ask the City to confirm and hold pricing until they answer."
        if row and row.get("_wo") and wo and row["_wo"] != wo and stage >= "10":
            return (f"Different work order at an address {ref(row)} already repaired: ask the City "
                    "\"do we need a new PO?\" before creating a new opportunity.")
        if row:
            return f"{ref(row)} already exists ({row['Stage']}); nothing to do on the request."
        return "No opportunity found for this request: check the monitor card, then create it in a session."
    if sub == "po":
        if not row:
            return "No opportunity matched this work order or address: find the job before anything else."
        if po and row.get("PO #") and po in row["PO #"]:
            return f"PO {po} is already on {ref(row)} ({row['Stage']}); make sure the repair is on Aaron's schedule."
        return f"Record PO {po or '(number not parsed)'} on {ref(row)} in Aspire, then the repair goes to Aaron's schedule."
    if sub == "cancel":
        return (f"City may be calling this job off: if so, close out {ref(row)} (bill any trip already made, "
                "otherwise mark it Lost). Confirm with Evelin first." if row
                else "City may be calling a job off but no opportunity matched: find the job.")
    if sub == "revise":
        return (f"City wants a revised quote: fix it with a change order on {ref(row)} and re-send. "
                "Never override P/P." if row else "City wants a revised quote but no opportunity matched.")
    if sub == "question":
        if NOT_EMERGENCY_RE.search(top):
            return ("City says it is not an emergency: do NOT reprice. Explain the subject line stated EMG "
                    "so it was scheduled as an emergency, and forward the original work order.")
        if ETA_RE.search(top) and row and stage >= "10":
            return "Job is already repaired: the completion report is the answer; no separate reply."
        if FEE_RE.search(top):
            return "Fee question: \"Emergency assessments are $150\" (standard $100); check each printed line shows it."
        return "Question for Evelin: review the email and her usual wording, no reply drafted."
    return "FYI or reply-all note; no action unless Evelin says so."


def step_city(ctx):
    rows = ctx.need_rows()
    token = ctx.graph()
    since = ctx.last_run
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    inbox = folder_messages(token, IRRIGATION_BOX, "inbox", "receivedDateTime", since_iso,
                            "id,subject,from,receivedDateTime,body,conversationId")
    city = [m for m in inbox
            if ((m.get("from") or {}).get("emailAddress") or {}).get("address", "").lower().endswith("@fortworthtexas.gov")]
    city.sort(key=lambda m: m["receivedDateTime"])

    sent_err, sent = None, []
    try:
        sent = folder_messages(token, IRRIGATION_BOX, "sentitems", "sentDateTime", since_iso,
                               "id,subject,toRecipients,sentDateTime,conversationId")
    except Exception as e:
        sent_err = str(e)[:200]

    def answered_by(m):
        got = parse = None
        rcv = m["receivedDateTime"]
        for s in sent:
            if s.get("conversationId") and s["conversationId"] == m.get("conversationId") and s["sentDateTime"] > rcv:
                got = s
                break
        return got

    lines, counts, answered_n = [], {}, 0
    for i, m in enumerate(city):
        subject = (m.get("subject") or "").strip()
        text = mon.html_to_text((m.get("body") or {}).get("content", ""))
        top = mon.top_of_message(text)
        label, sub = classify_city(subject, top)
        counts[label] = counts.get(label, 0) + 1
        wo = mon.parse_wo(top, subject) or mon.parse_wo(text, subject)
        addr = mon.parse_po_address(top, subject) if sub == "po" else mon.parse_address(text, subject)
        row = match_row(rows, wo, addr)
        po = (mon.PO_RE.search(top).group(1) if mon.PO_RE.search(top) else "") if sub == "po" else ""
        rec = recommend(sub, row, subject, top, po, wo)
        if sub == "po" and row and not (po and row.get("PO #") and po in row["PO #"]):
            ctx.needs.append(f"PO {po or '?'} received {pretty_when(datetime.fromisoformat(m['receivedDateTime'].replace('Z', '+00:00')))} "
                             f"but not recorded on {job_label(row)}")
        got = answered_by(m)
        if got:
            answered_n += 1
        else:
            if sub in ("question", "cancel", "revise") or (sub == "request" and "Emergency vs routine" in rec):
                ctx.decisions.append(f"City email ({label.lower()}) {street(addr)}: {rec}")
        rcv = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00"))
        where = job_label(row) if row else f"no opp matched ({street(addr)})"
        line = f"{pretty_when(rcv)} | {label}{' (' + sub + ')' if sub in ('cancel', 'revise') else ''} | WO {wo or '?'} | {where}"
        summary = one_liner(subject, top) if i < 12 and sub != "other" else ""
        if summary:
            line += f" | {summary}"
        line += f" || Recommend: {rec}"
        if got:
            sent_at = datetime.fromisoformat(got["sentDateTime"].replace("Z", "+00:00"))
            line += f" || Evelin already replied {pretty_when(sent_at)}"
        lines.append(line)

    since_txt = pretty_when(since)
    if not city:
        base = f"No City emails in the irrigation inbox since {since_txt}"
    else:
        parts = ", ".join(f"{n} {k.lower()}" for k, n in sorted(counts.items()))
        base = f"{len(city)} City email(s) since {since_txt}: {parts}; {answered_n} already answered by Evelin"
    # Her replies in Sent Items since the last run, answered or not.
    if sent_err:
        lines.append(f"❌ Sent Items could not be read: {sent_err}")
    elif sent:
        replied = [s for s in sent if any(
            (r.get("emailAddress") or {}).get("address", "").lower().endswith("@fortworthtexas.gov")
            for r in s.get("toRecipients") or [])]
        if replied:
            lines.append(f"Evelin sent {len(replied)} email(s) to the City since then: "
                         + "; ".join(sorted({(s.get('subject') or '')[:60] for s in replied})[:6]))
    return Res(FAIL if sent_err else OK, base + (f" (Sent Items unreadable: {sent_err})" if sent_err else ""), lines)


# ------------------------------------------------------ step 4: drive time ---

def overlap_hours(a, b, segments):
    """Clocked hours inside [a, b]: time between two clock punches that falls
    outside every clock segment (lunch) does not count as drive."""
    if b <= a:
        return 0.0
    total = 0.0
    for s, e in segments:
        lo, hi = max(a, s), min(b, e)
        if hi > lo:
            total += (hi - lo).total_seconds() / 3600
    return total


def step_drive(ctx):
    api = ctx.need_api()
    fw = ctx.fw_tickets()
    D = ctx.prev
    lo, hi = f"{D:%Y-%m-%d}T00:00:00Z", f"{D + timedelta(days=1):%Y-%m-%d}T00:00:00Z"
    entries = api.get("WorkTicketTimes", f"ContactID eq {JON_CONTACT_ID} and WorkTicketTimeDate ge {lo} and WorkTicketTimeDate lt {hi}")
    clocks = api.get("ClockTimes", f"ContactID eq {JON_CONTACT_ID} and ClockStart ge {lo} and ClockStart lt {hi}")
    real = sorted((e for e in entries if not e.get("DistributedTime") and (e.get("Hours") or 0) > 0
                   and e.get("StartTime") and e.get("EndTime")), key=lambda e: e["StartTime"])
    dist = {}
    for e in entries:
        if e.get("DistributedTime"):
            dist[e["WorkTicketID"]] = dist.get(e["WorkTicketID"], 0) + (e.get("Hours") or 0)
    if not any(e["WorkTicketID"] in fw for e in real):
        return Res(OK, f"Jon had no FW time yesterday ({D:%a %m/%d}).")

    segs = sorted((naive(c["ClockStart"]), naive(c["ClockEnd"])) for c in clocks if c.get("ClockStart") and c.get("ClockEnd"))
    if not segs:
        return Res(BLOCKED, f"Jon logged FW time {D:%m/%d} but no closed clock record exists, so drive cannot be computed")
    drive = {}
    prev_end = segs[0][0]
    for e in real:
        s, en = naive(e["StartTime"]), naive(e["EndTime"])
        drive[e["WorkTicketID"]] = drive.get(e["WorkTicketID"], 0) + overlap_hours(prev_end, s, segs)
        prev_end = max(prev_end, en)
    home = overlap_hours(prev_end, segs[-1][1], segs)
    tids = list(dict.fromkeys(e["WorkTicketID"] for e in real))
    for tid in tids:
        drive[tid] += home / len(tids)
    onsite = {}
    for e in real:
        onsite[e["WorkTicketID"]] = onsite.get(e["WorkTicketID"], 0) + (e.get("Hours") or 0)

    lines, flagged, undone = [], [], []
    for tid in tids:
        if tid not in fw:
            continue
        r, kind, t = fw[tid]
        wt = t["WorkTicketNumber"]
        est = round(drive[tid], 2)
        label = f"WT #{wt} ({kind}) {street(r['Address'])}: on site {onsite[tid]:.2f} hr, drive {est:.2f} hr"
        if tid in dist:
            diff = round(dist[tid] - est, 2)
            label += f", Distributed Time {dist[tid]:.2f} hr ({diff:+.2f})"
            if abs(diff) > DRIVE_TOLERANCE:
                label += f"  FLAG: off by more than {DRIVE_TOLERANCE:g} hr"
                flagged.append(f"WT #{wt} {street(r['Address'])}: Distributed Time {dist[tid]:.2f} hr vs drive "
                               f"{est:.2f} hr on {D:%m/%d}; ping Evelin in Teams and draft a note to Brenda")
        else:
            label += ", no Distributed Time yet"
            undone.append(wt)
        lines.append(label)

    br = sum(c.get("BreakTime") or 0 for c in clocks)
    if len(segs) >= 2:
        gaps = [f"{segs[i][1]:%I:%M %p}-{segs[i + 1][0]:%I:%M %p}".replace(" 0", " ") for i in range(len(segs) - 1)]
        lines.append(f"Break: clock-out {', '.join(gaps)}; BreakTime field {br:g} hr")
        no_break = False
    elif br > 0:
        lines.append(f"Break: BreakTime field {br:g} hr, single clock segment")
        no_break = False
    else:
        lines.append(f"FLAG: no break recorded on {D:%m/%d} (one clock segment, BreakTime 0)")
        no_break = True
        flagged.append(f"No break recorded for Jon on {D:%m/%d}; Aaron is to remind him to record breaks")
    lines.append(f"Final drive home {home:.2f} hr, split evenly over {len(tids)} ticket(s)")
    for f in flagged:
        ctx.decisions.append(f)
    summary = f"{len([t for t in tids if t in fw])} FW ticket(s) on {D:%a %m/%d}"
    if flagged:
        summary += f"; {len(flagged)} flag(s)"
    if undone:
        return Res(BLOCKED, f"{summary}. Distributed Time not posted yet for WT #{', #'.join(map(str, undone))}: "
                            f"waiting on Brenda's time verification ({(ctx.today - D).days} day(s)); "
                            "drive shown is my estimate", lines)
    return Res(OK, summary + ("" if flagged else "; every job within tolerance"), lines)


# ----------------------------------------------------- step 5: Brenda time ---

def step_brenda(ctx):
    fw = ctx.fw_tickets()
    times = tracker.CTX.get("times", [])
    by_job = {}
    for tm in times:
        if tm["WorkTicketID"] not in fw or (tm.get("Hours") or 0) <= 0 or tm.get("AcceptedDateTime"):
            continue
        r, kind, t = fw[tm["WorkTicketID"]]
        j = by_job.setdefault(r.get("Opp #") or street(r["Address"]), {"row": r, "wts": set(), "n": 0, "hrs": 0.0, "oldest": None})
        j["wts"].add(t["WorkTicketNumber"])
        j["n"] += 1
        j["hrs"] += tm.get("Hours") or 0
        d = tracker.day(tm.get("WorkTicketTimeDate") or tm.get("StartTime"))
        if d and (j["oldest"] is None or d < j["oldest"]):
            j["oldest"] = d
    if not by_job:
        return Res(OK, "Every FW time entry is verified by Brenda (nothing missing AcceptedDateTime).")
    lines, oldest = [], None
    for j in sorted(by_job.values(), key=lambda j: j["oldest"] or ctx.today):
        days = (ctx.today - j["oldest"]).days if j["oldest"] else 0
        oldest = max(oldest or 0, days)
        lines.append(f"{job_label(j['row'])}: WT #{', #'.join(str(w) for w in sorted(j['wts']))}, "
                     f"{j['n']} entr{'y' if j['n'] == 1 else 'ies'}, {j['hrs']:.2f} hr, waiting {days} day(s)")
    ctx.others.append(f"Brenda: {sum(j['n'] for j in by_job.values())} time entries on {len(by_job)} job(s) "
                      f"not verified, oldest waiting {oldest} day(s)")
    return Res(BLOCKED, f"Waiting on Brenda: {sum(j['n'] for j in by_job.values())} entries on {len(by_job)} job(s), "
                        f"oldest {oldest} day(s)", cap(lines))


# ------------------------------------------------- step 6: pre-invoice check ---

def override_check(ctx, rows):
    """Active Material lines with a P/P override and quantity > 1 on jobs at
    stage 09/10 need a change order (the invoice prints line by line)."""
    api = ctx.need_api()
    targets = {r["_main_id"]: r for r in rows if r.get("_main_id") and r["Stage"][:2] in ("09", "10")}
    if not targets:
        return []
    svcs = [s for s in api.get_in("OpportunityServices", "OpportunityID", list(targets))
            if not s.get("RemovedOpportunityRevisionID")]
    svc_opp = {s["OpportunityServiceID"]: s["OpportunityID"] for s in svcs}
    hits = {}
    for it in api.get_in("OpportunityServiceItems", "OpportunityServiceID", list(svc_opp)):
        if it.get("ItemType") == "Material" and it.get("OverridePrice") and (it.get("ItemQuantity") or 0) > 1:
            hits.setdefault(svc_opp[it["OpportunityServiceID"]], []).append(f"{it.get('ItemName')} x{it['ItemQuantity']:g}")
    return [(targets[oid], items) for oid, items in hits.items()]


def step_preinvoice(ctx):
    rows = ctx.need_rows()
    api = ctx.need_api()
    ready = tracker.invoice_check(rows, api)
    ctx.ready_now = ready
    seen = set(ctx.state.get("ready_seen", []))
    lines = []
    new = [r for r in ready if r["Opp #"] not in seen]
    for r in ready:
        oid = r.get("_main_id")
        assess = tracker.CTX.get("est_assess", {}).get(oid, 0) or 0
        repair = 0.0
        if r.get("_repair_t"):
            exp, got, _ = tracker.expected_repair_amount(api, r)
            repair = got if got is not None else (exp or 0)
        total = assess + repair
        tag = "NEWLY READY" if r["Opp #"] not in seen else "still ready"
        lines.append(f"{tag}: {job_label(r)}: total {money(total)} (assessment {money(assess)} + repair T&M {money(repair)})")
    blocked = [r for r in rows if r["Stage"][:2] == "10" and r not in ready]
    for r in blocked:
        why = "; ".join(r.get("_precheck") or []) or "see tracker"
        done = r.get("Repair Done")
        waiting = f", complete {(ctx.today - done).days} day(s)" if done else ""
        lines.append(f"BLOCKED: {job_label(r)}{waiting}: {why}")
        if "set the T&M Override" in why:
            ctx.needs.append(f"{job_label(r)}: set the T&M Override (invoice amount check)")
        if "verify parts" in why:
            ctx.needs.append(f"{job_label(r)}: verify parts against the estimate")
        if "over the PO" in why:
            ctx.decisions.append(f"{job_label(r)}: {why} (heads-up draft to the City?)")
    over = override_check(ctx, rows)
    for r, items in over:
        lines.append(f"CHANGE ORDER NEEDED: {job_label(r)}: P/P override on {', '.join(items)}")
        ctx.needs.append(f"{job_label(r)}: change order needed to remove P/P overrides ({', '.join(items)}); "
                         "confirm the revision start date with Evelin if the ticket is complete")
    summary = (f"{len(ready)} ready ({len(new)} newly), {len(blocked)} still blocked, "
               f"{len(over)} price-override change order(s) needed")
    ctx.new_ready = [r["Opp #"] for r in ready]
    return Res(OK, summary, cap(lines, 20))


# --------------------------------------------------------- step 7: invoices ---

def step_invoices(ctx):
    rows = ctx.need_rows()
    api = ctx.need_api()
    D = ctx.prev
    lo, hi = f"{D:%Y-%m-%d}T00:00:00Z", f"{D + timedelta(days=1):%Y-%m-%d}T00:00:00Z"
    invs = [i for i in api.get("Invoices", f"PropertyID eq {FW_PROPERTY} and InvoiceDate ge {lo} and InvoiceDate lt {hi}")
            if i.get("InvoiceVoid") != "Y"]
    fw_invoice_numbers = {t.get("InvoiceNumber") for _, _, t in ctx.fw_tickets().values() if t.get("InvoiceNumber")}
    lines = []
    for i in sorted(invs, key=lambda i: i["InvoiceNumber"]):
        row = next((r for r in rows if str(i["InvoiceNumber"]) in re.findall(r"(?<![\d,$.])\d{4,}(?!\d|[,.]\d)", r.get("Invoice #") or "")), None)
        tied = "tied to an FW ticket" if i["InvoiceNumber"] in fw_invoice_numbers else "not tied to an FW ticket"
        lines.append(f"Invoice {i['InvoiceNumber']}: {money(i.get('Amount') or 0)}"
                     f"{' ' + job_label(row) if row else ''}, email {i.get('EmailStatus') or 'unknown'}, {tied}")
    past = [r for r in rows if r["Stage"] == tracker.PAST_DUE_LABEL]
    bal = sum(r.get("Balance $") or 0 for r in past)
    for r in sorted(past, key=lambda r: -(r.get("Days Outstanding") or 0)):
        lines.append(f"PAST DUE: {job_label(r)}: {money(r.get('Balance $') or 0)}, {r.get('Days Outstanding')} days outstanding")
    total = sum(i.get("Amount") or 0 for i in invs)
    base = (f"{len(invs)} invoice(s) dated {D:%a %m/%d} totaling {money(total)}" if invs
            else f"No FW invoices dated {D:%a %m/%d}")
    return Res(OK, f"{base}; {len(past)} past due ({money(bal)})", cap(lines, 20))


# ------------------------------------------------------ step 8: inbox archive ---

def step_archive(ctx):
    mstate = db.load_state("fw-irrigation-monitor", {}) if db.is_configured() else {}
    log_ = mstate.get("archive_log") or []
    since = ctx.last_run
    recent = [h for h in log_ if h.get("at") and datetime.fromisoformat(h["at"]) > since]
    if recent:
        n = sum(h.get("count") or 0 for h in recent)
        return Res(OK, f"{n} irrigation@ email(s) archived since the last report "
                       f"({len(recent)} run(s): " + ", ".join(f"{h['date']} {h['count']}" for h in recent) + ")")
    if log_:
        h = log_[-1]
        return Res(OK, f"The archive did not run since the last report. Last run {h['date']}, {h['count']} moved.")
    if mstate.get("archived_on"):
        return Res(OK, f"Archive last ran {mstate['archived_on']} (the count was not recorded before this report; "
                       "it is recorded from the next run). Nothing newer since the last report.")
    return Res(OK, "The archive has never recorded a run (no archived_on in the monitor state).")


# ------------------------------------------------- step 9: Aaron's draft ---

def schedule_candidates(ctx):
    """([assessment lines], [repair lines]) not yet on Jon's schedule.
    Assessment tickets on Won FW opps with no scheduled visit; repair tickets
    on opps with a Customer PO and no scheduled visit. Open tickets only."""
    api = ctx.need_api()
    rows = ctx.need_rows()
    opps = {o["OpportunityID"]: o for o in api.get("Opportunities", f"PropertyID eq {FW_PROPERTY}")}
    cand = []                                       # (row, kind, ticket, opp)
    for r in rows:
        oid = r.get("_main_id")
        o = opps.get(oid)
        if not o or o.get("OpportunityStatusName") != "Won" or o.get("JobStatusName") in ("Lost", "Canceled", "Cancelled"):
            continue
        for t in r.get("_assess_t") or []:
            if t.get("OpportunityID") == oid and tracker.OPEN_TICKET(t):
                cand.append((r, "a", t, o))
        if str(o.get("CustomerPONum") or "").strip():
            for t in r.get("_repair_t") or []:
                if tracker.OPEN_TICKET(t):
                    cand.append((r, "r", t, o))
    if not cand:
        return [], []
    # Re-read the tickets and visits: only what is open and unscheduled right now.
    ids = [t["WorkTicketID"] for _, _, t, _ in cand]
    fresh = {t["WorkTicketID"]: t for t in api.get_in("WorkTickets", "WorkTicketID", ids)}
    all_ids = sorted({t["WorkTicketID"] for r, _, _, _ in cand for t in (r.get("_assess_t") or []) + (r.get("_repair_t") or [])})
    visits = api.get_in("WorkTicketVisits", "WorkTicketID", all_ids)
    sched = {v["WorkTicketID"] for v in visits if v.get("ScheduledDate")}
    vt = {v["WorkTicketVisitID"]: v["WorkTicketID"] for v in visits}
    notes_by_ticket = {}
    for n in api.get_in("WorkTicketVisitNotes", "WorkTicketVisitID", list(vt)):
        notes_by_ticket[n["WorkTicketID"]] = notes_by_ticket.get(n["WorkTicketID"], "") + " " + (n.get("Note") or "")
    out = {"a": [], "r": []}
    for r, kind, t, o in cand:
        tid = t["WorkTicketID"]
        if tid in sched or not tracker.OPEN_TICKET(fresh.get(tid, t)):
            continue
        # Started as an emergency stays an emergency, even if the City later
        # says otherwise (Evelin, 2026-12-01).
        text = " ".join([o.get("OpportunityName") or "", tracker.strip_html(o.get("ProposalDescription1"))])
        emerg = (r.get("_emergency") or "EXPEDITE" in (r.get("Needs Attention") or "")
                 or bool(re.search(r"\b(EMG|EMERGENCY)\b", text, re.I)))
        job_notes = " ".join(notes_by_ticket.get(x["WorkTicketID"], "")
                             for x in (r.get("_assess_t") or []) + (r.get("_repair_t") or []))
        line = f"{street(r['Address'])}, Opp #{r['Opp #']}, WT #{t['WorkTicketNumber']}"
        if emerg:
            line += " (EMERGENCY)"
        if "denisse" in job_notes.lower():
            line += " (Denisse on site)"
        out[kind].append((not emerg, t["WorkTicketNumber"], line))
    return ([x[2] for x in sorted(out["a"])], [x[2] for x in sorted(out["r"])])


def step_schedule_draft(ctx):
    assess, repairs = schedule_candidates(ctx)
    ctx.schedule_counts = (len(assess), len(repairs))
    if not (assess or repairs):
        return Res(OK, "Nothing to schedule, no draft")
    html = ("<html><body style=\"font-family:Arial,sans-serif;font-size:14px\">"
            "<p>Hi Aaron,</p>"
            "<p><b>Assessments to schedule</b></p>" + tracker._li(assess) +
            "<p><b>Repairs to schedule (PO received)</b></p>" + tracker._li(repairs) +
            "</body></html>")
    lines = [f"Assessment: {x}" for x in assess] + [f"Repair: {x}" for x in repairs]
    summary = f"Aaron scheduling draft created: {len(assess)} assessments, {len(repairs)} repairs"
    if DRY_RUN:
        return Res(OK, summary + " (dry run: not created)", lines)
    tracker.upsert_schedule_draft(ctx.graph(), tracker.SCHEDULE_SUBJECT, html)
    ctx.schedule_made = True
    return Res(OK, summary, lines)


# ------------------------------------------------------- closing sections ---

def section_drafts(ctx):
    """FW-related drafts waiting in Evelin's mailbox and irrigation@ Drafts."""
    out, errs = [], []
    try:
        token = ctx.graph()
    except Exception as e:
        token = None
        errs.append(f"\u274c Could not read Drafts (Graph): {str(e)[:160]}")
    for box, name in () if token is None else ((EVELIN_BOX, "Evelin's mailbox"), (IRRIGATION_BOX, "irrigation@")):
        try:
            url = (f"https://graph.microsoft.com/v1.0/users/{box}/mailFolders/drafts/messages"
                   "?$select=subject,lastModifiedDateTime,toRecipients&$top=100")
            for m in graph_list(token, url, 200):
                if FW_DRAFT_RE.search(m.get("subject") or "") and not (
                        box == EVELIN_BOX and ctx.schedule_made and (m.get("subject") or "") == tracker.SCHEDULE_SUBJECT):
                    mod = datetime.fromisoformat(m["lastModifiedDateTime"].replace("Z", "+00:00"))
                    if (ctx.now - mod).days > 14:
                        continue
                    out.append(f"Draft in {name}: \"{(m.get('subject') or '')[:90]}\" "
                               f"({(ctx.now - mod).days} day(s) old), not sent")
        except Exception as e:
            errs.append(f"❌ Could not read Drafts in {name}: {str(e)[:160]}")
    if ctx.schedule_counts and sum(ctx.schedule_counts) and (DRY_RUN or ctx.schedule_made):
        a, r = ctx.schedule_counts
        out.insert(0, f"Draft to send: \"{tracker.SCHEDULE_SUBJECT}\" to Aaron ({a} assessment(s), {r} repair(s))"
                      + (" (dry run: would be in your Drafts)" if DRY_RUN and not ctx.schedule_made else ""))
    return out + errs


def section_needs(ctx):
    rows = ctx.rows or []
    out = list(ctx.needs)
    try:
        todo = (db.load_state("fw-opps-to-finish", {"opps": []}) if db.is_configured() else {}).get("opps", [])
        for o in todo:
            out.append("Opportunity to finish in Aspire (monitor created the shell): "
                       + (json.dumps(o, default=str)[:140] if not isinstance(o, (str, int)) else str(o)))
    except Exception as e:
        out.append(f"❌ Could not read the opps-to-finish queue: {str(e)[:160]}")
    times = tracker.CTX.get("times", [])
    seen_po = {x for x in out if x.startswith("PO ")}
    for r in rows:
        note = r.get("Needs Attention") or ""
        m = re.search(r"PO (\d{4,6}) came in", note)
        if m and not any(f"PO {m.group(1)}" in x and job_label(r) in x for x in seen_po):
            out.append(f"PO {m.group(1)} is in the inbox but not recorded on {job_label(r)}")
        # Assessment time verified, no revision yet: Claude builds the change order.
        if r["Stage"][:2] == "03" and "Add Jon's parts" in note:
            tids = {t["WorkTicketID"] for t in r.get("_assess_t") or []}
            ents = [tm for tm in times if tm["WorkTicketID"] in tids and (tm.get("Hours") or 0) > 0]
            if ents and all(tm.get("AcceptedDateTime") for tm in ents):
                out.append(f"{job_label(r)}: assessment time verified by Brenda, no revision yet: build the change order")
            elif ents:
                ctx.others.append(f"{job_label(r)}: assessed, waiting on Brenda before the change order")
    # Dedupe, keep order.
    return list(dict.fromkeys(out))


def section_others(ctx):
    rows = ctx.rows or []
    out = list(dict.fromkeys(ctx.others))
    sent_on = tracker.CTX.get("sent_on", {})
    for r in rows:
        if r["Stage"][:2] == "05" and r.get("Opp #"):
            s = sent_on.get(r.get("_main_id"))
            when = f"proposal sent {tracker.day(s):%m/%d}, {(ctx.today - tracker.day(s)).days} day(s) ago" if s else "proposal send date not found"
            out.append(f"City PO pending: {job_label(r)} ({when})")
    if ctx.schedule_counts and sum(ctx.schedule_counts):
        a, r = ctx.schedule_counts
        out.append(f"Aaron: {a} assessment(s) and {r} repair(s) to schedule once you send his draft")
    return out


# ------------------------------------------------------------------ render ---

STEPS = [
    ("1. Tracker refreshed", step_tracker),
    ("2. Completion reports", step_completions),
    ("3. City emails", step_city),
    ("4. Drive-time check", step_drive),
    ("5. Brenda time verification", step_brenda),
    ("6. Pre-invoice check", step_preinvoice),
    ("7. Invoices", step_invoices),
    ("8. Inbox archive", step_archive),
    ("9. Aaron scheduling draft", step_schedule_draft),
]


def brief(results, sections):
    """(needs_you, others, money) for the short daily email. Evelin reads only what
    needs her (2026-12-14: the full report was too long to read). The step detail
    and "Needs a session" items are Claude's work list; they go to the log."""
    res = {t.split(". ", 1)[-1]: r for t, r in results}
    sec = dict(sections)
    needs = list(sec.get("Waiting on you", []))
    needs += [f"{t} could not run: {r.summary}" for t, r in res.items() if r.status == FAIL]
    for t in ("Completion reports", "Pre-invoice check"):
        r = res.get(t)
        if r and r.status == BLOCKED:
            needs.append(f"{t}: {r.summary}")
    others, pos = [], []
    for x in sec.get("Waiting on others", []):
        (pos if x.startswith("City PO pending") else others).append(x)
    if pos:
        others.insert(0, f"City: {len(pos)} PO(s) pending on proposals already sent")
    b = res.get("Brenda time verification")
    if b and b.status == BLOCKED:
        others = [x for x in others if not x.startswith("Brenda")]
        others.insert(0, "Brenda: " + b.summary.replace("Waiting on Brenda: ", ""))
    money_bits = []
    r = res.get("Pre-invoice check")
    m = r and re.match(r"(\d+) ready", r.summary)
    if m:
        money_bits.append(f"{m.group(1)} job(s) ready for Carlos to invoice")
    r = res.get("Invoices")
    m = r and re.search(r"(\d+) past due \(([^)]*)\)", r.summary)
    if m and m.group(1) != "0":
        money_bits.append(f"{m.group(1)} past due ({m.group(2)})")
    return list(dict.fromkeys(needs)), list(dict.fromkeys(others)), "; ".join(money_bits)


def render_brief_html(subject, needs, others, money_line):
    css = "font-family:Arial,sans-serif;font-size:14px;color:#111"
    ul = lambda xs: ("<ul style=\"margin:2px 0 10px 18px;padding:0\">"
                     + "".join(f"<li>{escape(x)}</li>" for x in xs) + "</ul>")
    h = [f"<html><body style=\"{css}\">"]
    h.append("<p><b>Needs you</b></p>" + (ul(needs) if needs else "<p>Nothing today.</p>"))
    if others:
        h.append("<p><b>Waiting on others</b></p>" + ul(others))
    if money_line:
        h.append(f"<p style=\"color:#444\"><b>Money:</b> {escape(money_line)}</p>")
    h.append("</body></html>")
    return "".join(h)


def render_brief_plain(subject, needs, others, money_line):
    out = [subject, "", "Needs you"] + ([f"  - {x}" for x in needs] or ["  Nothing today."])
    if others:
        out += ["", "Waiting on others"] + [f"  - {x}" for x in others]
    if money_line:
        out += ["", f"Money: {money_line}"]
    return "\n".join(out)


def render_html(subject, results, sections, ctx, heading="Completed this morning"):
    css = "font-family:Arial,sans-serif;font-size:14px;color:#111"
    h = [f"<html><body style=\"{css}\">",
         f"<p style=\"font-size:16px\"><b>{escape(subject)}</b><br>"
         f"<span style=\"color:#666;font-size:12px\">Generated {ctx.now.astimezone(CENTRAL):%A %m/%d/%y %I:%M %p} Central. "
         "Read only: nothing was sent to the City and nothing was changed in Aspire.</span></p>",
         f"<p><b>{escape(heading)}</b></p>"]
    for title, res in results:
        h.append(f"<p style=\"margin:10px 0 2px\">{ICON[res.status]} <b>{escape(title)}</b>: {escape(res.summary)}</p>")
        if res.details:
            h.append("<ul style=\"margin:2px 0 6px 18px;padding:0\">"
                     + "".join(f"<li>{escape(d)}</li>" for d in res.details) + "</ul>")
    for title, items in sections:
        h.append(f"<p style=\"margin-top:18px\"><b>{escape(title)}</b></p>")
        h.append("<ul style=\"margin:2px 0 6px 18px;padding:0\">"
                 + ("".join(f"<li>{escape(i)}</li>" for i in items) if items else "<li>Nothing.</li>") + "</ul>")
    h.append("</body></html>")
    return "".join(h)


def render_plain(subject, results, sections, ctx, full=True, heading="Completed this morning"):
    out = [subject, ""]
    out.append(heading)
    for title, res in results:
        out.append(f"{ICON[res.status]} {title}: {res.summary}")
        if full:
            out += [f"    - {d}" for d in res.details]
    for title, items in sections:
        out += ["", title]
        out += [f"  - {i}" for i in items] if (full and items) else ([f"  ({len(items)} item(s))"] if items else ["  - Nothing."])
    return "\n".join(out)


def send_report(subject, html, plain):
    sender = os.environ.get("GMAIL_EMAIL")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not sender or not password:
        raise RuntimeError("GMAIL_EMAIL / GMAIL_APP_PASSWORD not set")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr(("Black Hill FW Tracker", sender))   # same sender as the tracker email
    msg["To"] = ", ".join(TO)
    msg.attach(MIMEText(plain, "plain"))
    msg.attach(MIMEText(html, "html"))
    with smtplib.SMTP("smtp.gmail.com", 587) as s:
        s.starttls()
        s.login(sender, password)
        s.sendmail(sender, TO, msg.as_string())
    log(f"Report sent to {len(TO)} recipient")


# -------------------------------------------------------------------- main ---

def inbox_check(run):
    """City emails in irrigation@ since the last check (or the morning report),
    each matched to its job with a recommendation. Read only."""
    ctx = Ctx()
    now_c = ctx.now.astimezone(CENTRAL)
    slot = f"inbox-{ctx.today:%Y-%m-%d}-{now_c.hour:02d}"
    log("FW inbox check starting")
    if not FORCE and not DRY_RUN:
        if now_c.weekday() >= 5:
            log("Skipping - weekend")
            return
        if now_c.hour not in CHECK_HOURS:
            log(f"Skipping - Central hour is {now_c.hour:02d}, checks run at {CHECK_HOURS}")
            return
        if db.is_processed(SCRIPT, slot):
            log("Skipping - this check already ran")
            return
    marks = []
    for key in (STATE, CHECK_STATE):
        try:
            st = db.load_state(key, {}) if db.is_configured() else {}
            if st.get("last_run"):
                marks.append(datetime.fromisoformat(st["last_run"]))
        except Exception as e:
            log(f"state read failed ({key}): {e}")
    ctx.last_run = max(marks) if marks else datetime.combine(ctx.today, dtime(7, 30), CENTRAL).astimezone(timezone.utc)
    ctx.last_run = max(ctx.last_run, ctx.now - timedelta(days=3))
    try:
        ctx.api = tracker.Aspire(tracker.load_config())
        ctx.rows = tracker.build_rows(ctx.api)
        run.records = len(ctx.rows)
    except Exception as e:
        ctx.rows_err = ctx.api_err = f"{type(e).__name__}: {e}"[:300]
    try:
        res = step_city(ctx)
    except Exception as e:
        res = Res(FAIL, f"{type(e).__name__}: {e}"[:400])
    sections = [("Waiting on you", list(dict.fromkeys(ctx.decisions))),
                ("Needs a session", list(dict.fromkeys(ctx.needs)))]
    when = f"{now_c:%I:%M %p}".lstrip("0").lower()
    subject = f"FW Irrigation inbox check, {now_c:%a} {now_c.month}/{now_c.day} {when}"
    results = [("City emails", res)]
    html = render_html(subject, results, sections, ctx, heading="Irrigation inbox checked")
    plain = render_plain(subject, results, sections, ctx, heading="Irrigation inbox checked")
    if DRY_RUN:
        print("\n" + render_plain(subject, results, sections, ctx, full=not IN_CI, heading="Irrigation inbox checked"))
        return
    send_report(subject, html, plain)
    if not FORCE:
        db.mark_processed(SCRIPT, slot, note=subject)
    if res.status == OK:
        db.save_state(CHECK_STATE, {"last_run": ctx.now.isoformat()})
    if res.status == FAIL:
        raise RuntimeError(f"Inbox check failed: {res.summary}")


def main(run):
    if INBOX_CHECK:
        return inbox_check(run)
    ctx = Ctx()
    log("FW daily report starting")
    now_c = ctx.now.astimezone(CENTRAL)
    if not FORCE and not DRY_RUN:
        if now_c.weekday() >= 5:
            log("Skipping - weekend")
            return
        if now_c.hour not in REPORT_HOURS:
            log(f"Skipping - Central hour is {now_c.hour:02d}, report goes out at {REPORT_HOURS}")
            return
        if db.is_processed(SCRIPT, f"{ctx.today:%Y-%m-%d}"):
            log("Skipping - today's report was already sent")
            return

    try:
        ctx.state = db.load_state(STATE, {}) if db.is_configured() else {}
    except Exception as e:
        log(f"state read failed: {e}")
    try:
        ctx.last_run = datetime.fromisoformat(ctx.state["last_run"])
    except Exception:
        ctx.last_run = datetime.combine(ctx.prev, dtime(7, 30), CENTRAL).astimezone(timezone.utc)
    ctx.last_run = max(ctx.last_run, ctx.now - timedelta(days=10))

    try:
        ctx.api = tracker.Aspire(tracker.load_config())
        ctx.rows = tracker.build_rows(ctx.api)
        run.records = len(ctx.rows)
    except Exception as e:
        ctx.rows_err = ctx.api_err = f"{type(e).__name__}: {e}"[:300]
        if ctx.api is not None:
            ctx.api_err = None
        log(f"tracker data failed: {ctx.rows_err}")

    results = []
    for title, fn in STEPS:
        try:
            res = fn(ctx)
        except Exception as e:                      # flag and continue
            res = Res(FAIL, f"{type(e).__name__}: {e}"[:400])
            log(f"step failed: {title}: {res.summary}")
        results.append((title, res))

    sections = []
    for title, fn in (("Waiting on you", None), ("Needs a session", section_needs), ("Waiting on others", section_others)):
        try:
            if fn is None:
                items = section_drafts(ctx) + list(dict.fromkeys(ctx.decisions))
            else:
                items = fn(ctx)
        except Exception as e:
            items = [f"❌ {type(e).__name__}: {str(e)[:200]}"]
        sections.append((title, items))

    needs, others, money_line = brief(results, sections)
    n = len(needs)
    subject = (f"FW {now_c:%a} {now_c.month}/{now_c.day}: "
               + (f"{n} thing{'s' if n != 1 else ''} need{'' if n != 1 else 's'} you" if n else "nothing needs you"))
    html = render_brief_html(subject, needs, others, money_line)
    plain = render_brief_plain(subject, needs, others, money_line)
    # The full step-by-step report stays in the run log for Claude's sessions.
    print("\n" + render_plain(subject, results, sections, ctx, full=not IN_CI))

    if DRY_RUN:
        out = os.environ.get("TRACKER_OUT_DIR", "/tmp")
        path = os.path.join(out, f"fw-daily-report-{ctx.today:%Y-%m-%d}.html")
        with open(path, "w") as f:
            f.write(html)
        print("\n=== EMAIL ===\n" + plain)
        log(f"Dry run - wrote {path}")
        return

    send_report(subject, html, plain)
    if not FORCE:
        db.mark_processed(SCRIPT, f"{ctx.today:%Y-%m-%d}", note=subject)
    state = dict(ctx.state)
    state["last_run"] = ctx.now.isoformat()
    state["ready_seen"] = sorted(set(getattr(ctx, "new_ready", state.get("ready_seen", []))))
    db.save_state(STATE, state)


if __name__ == "__main__":
    with db.track(SCRIPT) as run:
        main(run)
