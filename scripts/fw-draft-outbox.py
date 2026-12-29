#!/usr/bin/env python3
"""FW draft outbox: lets a machine with no Microsoft sign-in create Outlook drafts.

The machine queues the draft in Supabase (private, so nothing about the job
lands in this public repo, its logs or workflow inputs) and dispatches the
fw-draft-outbox workflow, which creates the draft with the app's Graph
credentials. It only ever creates drafts; nothing here can send mail.

  python3 fw-draft-outbox.py --queue job.json [--no-dispatch]  # local: queue + dispatch
  python3 fw-draft-outbox.py --status <id>                     # local: check a job
  python3 fw-draft-outbox.py                                   # CI: create the drafts

Job file:
  {"mailbox": "owner" | "irrigation", "mode": "new" | "reply_all" | "reply",
   "reply_to_message_id": "...",        (reply modes; an id from that mailbox)
   "skip_if_replied": true,             (reply modes; optional, default true)
   "conversation_id": "...",            (reply modes; optional)
   "original_received": "...",          (reply modes; optional, ISO time with zone)
   "subject": "...",                    (required for "new")
   "to": [...], "cc": [...],            (optional; on a reply they replace the defaults)
   "html_body": "...",                  (required, unless "items" is given)
   "attachments": [{"name": "...", "path": "..."}]}

A job that lists several things to send gives "items" in place of "html_body",
and the workflow leaves out the ones already sent:
   "items": [{"token": "#1234", "html": "...", "attachments": [...]}],
   "html_intro": "...", "html_outro": "...",   (optional, around a <ul> of the items)
   "skip_if_sent_days": 30,                    (optional, 1 to 365)
   "subject": "Proposals: {n} Irrigation Repairs"   ({n} = items kept)
An item is dropped when its token is in the subject or body of a message in the
chosen mailbox's Sent Items or Drafts from that many days. Attachment names are
not read, so the token has to be text that the sent email itself contains. Put it
in the item's html too, or the next check cannot see this draft. Each item's
html goes inside an <li>. Top-level attachments go on the draft whichever items
are kept. If every item is dropped, no draft is made.

With skip_if_replied, no reply draft is made when the chosen mailbox's Sent
Items or Drafts already holds a message in the same conversation that was sent
or started after the original arrived; the job ends skipped_already_replied.
conversation_id and original_received are read from the original if not given.

Each job is its own state row (fw-draft-outbox:<id>), so queuing a job while the
workflow is running cannot overwrite what the workflow records.
"""
import argparse
import base64
import html
import importlib.util
import json
import mimetypes
import os
import re
import subprocess
import sys
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import db  # noqa: E402

KEY = "fw-draft-outbox"
WORKFLOW = "fw-draft-outbox.yml"
REPO = "emontenegro-bh/blackhill-lead-monitor"
MAILBOXES = ("owner", "irrigation")
MODES = {"new": None, "reply": "createReply", "reply_all": "createReplyAll"}
MAX_ATTACHMENT = 3 * 1024 * 1024       # Graph's limit for a one-request attachment
MAX_TOTAL = 20 * 1024 * 1024
MAX_TRIES = 3
DEFAULT_SENT_DAYS = 30
SENT_FOLDERS = ("sentitems", "drafts")
MAX_PAGES = 200                        # of 50 messages; past this, fail rather than guess
GRAPH_ROOT = "https://graph.microsoft.com/v1.0"


# ------------------------------------------------------------------ state ---

def _row(job_id):
    return f"{KEY}:{job_id}"


def _save(job):
    db.save_state(_row(job["id"]), job)


def _pending_names():
    rows = db._request(
        "GET", "automation_state?select=name"
               f"&name=like.{urllib.parse.quote(KEY + ':', safe='')}*"
               "&state-%3E%3Estatus=in.(queued,failed)&order=updated_at.asc") or []
    return [r["name"] for r in rows]


# ------------------------------------------------------------------ queue ---

def _addresses(job, field):
    value = job.get(field) or []
    if not isinstance(value, list) or not all(isinstance(a, str) and "@" in a for a in value):
        raise ValueError(f"{field} must be a list of email addresses")
    return value


def _check_reply_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_\-=+]+", value):
        raise ValueError("reply_to_message_id is missing or not a Graph message id")
    return value


def _check_conversation_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_\-=+/]+", value):
        raise ValueError("conversation_id is not a Graph conversation id")
    return value


def _when(value):
    """An ISO time with a zone, as an aware datetime."""
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        when = None
    if when is None or when.tzinfo is None:
        raise ValueError("original_received must be an ISO time with a time zone")
    return when


def _attachments(entries, base_dir, sizes):
    """Read attachment files. `sizes` collects their lengths across the whole job."""
    if not isinstance(entries, (list, type(None))):
        raise ValueError("attachments must be a list")
    attachments = []
    for item in entries or []:
        if not isinstance(item, dict) or not item.get("path"):
            raise ValueError("each attachment needs a path")
        path = os.path.join(base_dir, os.path.expanduser(item["path"]))
        name = item.get("name") or os.path.basename(path)
        with open(path, "rb") as f:
            data = f.read(MAX_ATTACHMENT + 1)
        if not data:
            raise ValueError(f"attachment is empty: {name}")
        if len(data) > MAX_ATTACHMENT:
            raise ValueError(f"attachment is over {MAX_ATTACHMENT // 1048576} MB, "
                             f"which this outbox does not upload: {name}")
        sizes.append(len(data))
        if sum(sizes) > MAX_TOTAL:
            raise ValueError(f"attachments total more than {MAX_TOTAL // 1048576} MB")
        attachments.append({"name": name,
                            "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                            "content": base64.b64encode(data).decode()})
    return attachments


def _items(entries, base_dir, sizes):
    if not isinstance(entries, list) or not entries:
        raise ValueError("items must be a non-empty list")
    items, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"token", "html", "attachments"}:
            raise ValueError("each item takes only token, html and attachments")
        token, body = entry.get("token"), entry.get("html")
        if not isinstance(token, str) or not re.search(r"[^\W_]", token):
            raise ValueError("each item needs a token with a letter or digit in it")
        token = " ".join(token.split())
        if token.lower() in seen:
            raise ValueError(f"token used twice: {token}")
        seen.add(token.lower())
        if not isinstance(body, str) or not body.strip():
            raise ValueError(f"item {token} needs html")
        items.append({"token": token, "html": body,
                      "attachments": _attachments(entry.get("attachments"), base_dir, sizes)})
    return items


def build_job(spec, base_dir):
    """Validate a job file and return the job to store. Raises ValueError."""
    if not isinstance(spec, dict):
        raise ValueError("job file must hold one JSON object")
    unknown = set(spec) - {"mailbox", "mode", "reply_to_message_id", "subject",
                           "to", "cc", "html_body", "attachments", "items",
                           "html_intro", "html_outro", "skip_if_sent_days",
                           "skip_if_replied", "conversation_id", "original_received"}
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(sorted(unknown))}")
    mailbox, mode = spec.get("mailbox"), spec.get("mode")
    if mailbox not in MAILBOXES:
        raise ValueError(f"mailbox must be one of: {', '.join(MAILBOXES)}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of: {', '.join(MODES)}")
    body = spec.get("html_body")
    if "items" in spec:
        if "html_body" in spec:
            raise ValueError("give html_body or items, not both")
    else:
        extra = [f for f in ("html_intro", "html_outro", "skip_if_sent_days") if f in spec]
        if extra:
            raise ValueError(f"{', '.join(extra)} only go with items")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("html_body is required")
    subject = spec.get("subject") or ""
    if not isinstance(subject, str):
        raise ValueError("subject must be text")
    if mode == "new":
        if not subject.strip():
            raise ValueError("subject is required for a new draft")
        if spec.get("reply_to_message_id"):
            raise ValueError("reply_to_message_id only goes with a reply mode")

    reply_check = {}
    if mode == "new":
        extra = [f for f in ("skip_if_replied", "conversation_id", "original_received") if f in spec]
        if extra:
            raise ValueError(f"{', '.join(extra)} only go with a reply mode")
    else:
        skip = spec.get("skip_if_replied", True)
        if type(skip) is not bool:
            raise ValueError("skip_if_replied must be true or false")
        reply_check["skip_if_replied"] = skip
        if spec.get("conversation_id") is not None:
            reply_check["conversation_id"] = _check_conversation_id(spec["conversation_id"])
        if spec.get("original_received") is not None:
            _when(spec["original_received"])
            reply_check["original_received"] = spec["original_received"]

    sizes = []
    job = {"id": uuid.uuid4().hex[:12], "status": "queued", "tries": 0,
           "queued_at": datetime.now(timezone.utc).isoformat(),
           "mailbox": mailbox, "mode": mode,
           "reply_to_message_id": None if mode == "new" else _check_reply_id(spec.get("reply_to_message_id")),
           "subject": subject, "to": _addresses(spec, "to"), "cc": _addresses(spec, "cc"),
           "attachments": _attachments(spec.get("attachments"), base_dir, sizes), **reply_check}
    if "items" not in spec:
        job["html_body"] = body
        return job

    for field in ("html_intro", "html_outro"):
        job[field] = spec.get(field) or ""
        if not isinstance(job[field], str):
            raise ValueError(f"{field} must be text")
    days = spec.get("skip_if_sent_days", DEFAULT_SENT_DAYS)
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("skip_if_sent_days must be a whole number from 1 to 365")
    job["skip_if_sent_days"] = days
    job["items"] = _items(spec["items"], base_dir, sizes)
    return job


def queue(path, dispatch=True):
    try:
        with open(path, encoding="utf-8-sig") as f:
            job = build_job(json.load(f), os.path.dirname(os.path.abspath(path)))
    except (OSError, ValueError) as e:          # local only, so the detail is safe to show
        print(f"not queued: {e}")
        return 2
    _save(job)
    items = job.get("items") or []
    files = len(job["attachments"]) + sum(len(i["attachments"]) for i in items)
    print(f"queued job {job['id']} ({files} attachment(s)"
          + (f", {len(items)} item(s)" if items else "") + ")")
    if not dispatch:
        print("dispatch skipped")
        return 0
    try:
        r = subprocess.run(["gh", "workflow", "run", WORKFLOW, "-R", REPO],
                           capture_output=True, text=True)
        error = r.stderr.strip() if r.returncode else ""
    except OSError as e:
        error = str(e)
    print("dispatch", f"FAILED (the job stays queued): {error}" if error else "ok")
    return 1 if error else 0


def status(job_id):
    job = db.load_state(_row(job_id), {})
    if not job:
        print("no such job")
        return 1
    line = f"{job_id}: {job['status']}, tries {job.get('tries', 0)}/{MAX_TRIES}"
    if job["status"] == "done":
        line += ", draft " + ("was created (already sent when last checked)"
                              if job.get("already_sent") else "created and read back")
    elif job["status"] == "skipped_already_replied":
        line += ", no draft: the conversation already has a later reply or draft"
    elif job["status"] == "skipped_all_sent":
        line += ", no draft: every item was already in Sent Items or Drafts"
    elif job.get("error"):
        line += f", last error {job['error']}"
    if "skipped_count" in job:
        line += f"; {job['kept_count']} item(s) kept, {job['skipped_count']} skipped"
    print(line)
    return 0


# ---------------------------------------------------------------- deliver ---

def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Graph:
    """The tracker's Graph call, behind a guard: this script never sends."""

    def __init__(self):
        # Mailboxes come from the same settings the FW scripts draft into.
        self.tracker = _load("fw_tracker", "fw-irrigation-tracker.py")
        mon = _load("fw_monitor", "fw-irrigation-monitor.py")
        self.mailboxes = {"owner": self.tracker.DRAFT_MAILBOX, "irrigation": mon.MAILBOX}
        self.token = mon.get_token()

    def call(self, method, path, body=None):
        if "/send" in path.lower():
            raise PermissionError("this outbox never sends mail")
        return self.tracker.graph_call(self.token, method, path, body)


def _recipients(addrs):
    return [{"emailAddress": {"address": a}} for a in addrs]


def _with_reply_text(new, quoted):
    """Put the new text above the quoted thread Graph built for the reply."""
    tag = re.search(r"<body[^>]*>", quoted, re.IGNORECASE)
    if not tag:
        return new + quoted
    return quoted[:tag.end()] + new + quoted[tag.end():]


def _plain(markup):
    """Visible text of an HTML body. Inline tags vanish, so a number Outlook split
    across spans stays whole; block tags separate words."""
    text = re.sub(r"(?is)<(style|script)\b.*?</\1\s*>|<!--.*?-->", " ", markup)
    text = re.sub(r"(?i)</?(address|blockquote|body|br|div|h[1-6]|head|hr|li|ol|p|table|"
                  r"td|th|tr|ul)\b[^>]*>", " ", text)
    return " ".join(html.unescape(re.sub(r"<[^>]*>", "", text)).split())


def _mentions(token, text):
    """Whole-word match: "408" is not in "4082", "4,082" or "408.50"."""
    pattern = re.escape(token)
    if token[0].isalnum():
        pattern = r"(?<![^\W_])(?<!\d[.,])" + pattern
    if token[-1].isalnum():
        pattern += r"(?![^\W_])(?![.,]\d)"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _found_tokens(graph, job):
    """The job's tokens that a recent sent message or draft already carries.
    Raises if a folder cannot be read in full: no draft is better than a repeat."""
    since = datetime.now(timezone.utc) - timedelta(days=job["skip_if_sent_days"])
    query = urllib.parse.urlencode(
        {"$filter": f"sentDateTime ge {since:%Y-%m-%dT%H:%M:%SZ}",
         "$select": "subject,body,sentDateTime", "$top": "50"},
        quote_via=urllib.parse.quote, safe="$,")
    left, found = {i["token"] for i in job["items"]}, set()
    for folder in SENT_FOLDERS:
        path = f"/users/{graph.mailboxes[job['mailbox']]}/mailFolders/{folder}/messages?{query}"
        pages = 0
        while path and left:
            pages += 1
            if pages > MAX_PAGES:
                raise RuntimeError("too many messages to check")
            _, page = graph.call("GET", path)
            if not page or "value" not in page:
                raise RuntimeError("folder could not be listed")
            for msg in page["value"]:
                subject = " ".join((msg.get("subject") or "").split())
                body = _plain((msg.get("body") or {}).get("content") or "")
                hit = {t for t in left if _mentions(t, subject) or _mentions(t, body)}
                found |= hit
                left -= hit
            path = page.get("@odata.nextLink")
            if path:
                if not path.startswith(GRAPH_ROOT + "/"):
                    raise RuntimeError("unexpected next page link")
                path = path[len(GRAPH_ROOT):]
    return found


def _pages(graph, path):
    """Every message a listing returns. Raises if it cannot be read in full:
    no draft is better than a repeat."""
    pages = 0
    while path:
        pages += 1
        if pages > MAX_PAGES:
            raise RuntimeError("too many messages to check")
        _, page = graph.call("GET", path)
        if not page or "value" not in page:
            raise RuntimeError("folder could not be listed")
        yield from page["value"]
        path = page.get("@odata.nextLink")
        if path:
            if not path.startswith(GRAPH_ROOT + "/"):
                raise RuntimeError("unexpected next page link")
            path = path[len(GRAPH_ROOT):]


def _query(**params):
    return urllib.parse.urlencode({f"${k}": v for k, v in params.items()},
                                  quote_via=urllib.parse.quote, safe="$,")


def _already_replied(graph, job):
    """True if Sent Items or Drafts holds a message in the original's
    conversation that was sent or started after the original arrived."""
    box = f"/users/{graph.mailboxes[job['mailbox']]}"
    conversation, received = job.get("conversation_id"), job.get("original_received")
    if not conversation or not received:
        source = _check_reply_id(job["reply_to_message_id"])
        _, original = graph.call("GET", f"{box}/messages/{source}?$select=conversationId,receivedDateTime")
        if not original:
            raise RuntimeError("original message not found")
        conversation = conversation or _check_conversation_id(original.get("conversationId"))
        received = received or original.get("receivedDateTime")
    after = _when(received)

    select = "conversationId,sentDateTime,createdDateTime"
    for folder in SENT_FOLDERS:
        path = f"{box}/mailFolders/{folder}/messages?"
        # A draft counts from when it was started, a sent message from when it left.
        stamp = "createdDateTime" if folder == "drafts" else "sentDateTime"

        def later(listing):
            return any(m.get("conversationId") == conversation and m.get(stamp)
                       and _when(m[stamp]) > after for m in _pages(graph, listing))

        try:
            found = later(path + _query(filter=f"conversationId eq '{conversation}'",
                                        select=select, top="50"))
        except RuntimeError as e:
            if " 400: " not in str(e):              # only an unsupported filter falls back
                raise
            since = after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            found = later(path + _query(filter=f"{stamp} ge {since}", select=select, top="50"))
        if found:
            return True
    return False


def _compose(job):
    """The subject, body and attachments to draft, less any dropped items."""
    if "items" not in job:
        return {k: job[k] for k in ("subject", "html_body", "attachments")}
    kept = [i for i in job["items"] if i["token"] not in job["dropped_tokens"]]
    bullets = "".join(f"<li>{i['html']}</li>" for i in kept)
    return {"subject": job["subject"].replace("{n}", str(len(kept))),
            "html_body": f"{job['html_intro']}<ul>{bullets}</ul>{job['html_outro']}",
            "attachments": job["attachments"] + [a for i in kept for a in i["attachments"]]}


def _discard_partial(graph, job):
    """Remove the half-built draft left by an earlier try, so a retry cannot
    leave two. Returns "clear", "sent" or "gone"."""
    path = f"/users/{graph.mailboxes[job['mailbox']]}/messages/{job['partial_id']}"
    _, msg = graph.call("GET", path + "?$select=id,isDraft")
    if not msg:
        return "gone"
    if not msg.get("isDraft"):
        return "sent"
    graph.call("DELETE", path)
    job.pop("partial_id")
    _save(job)
    return "clear"


def _create(graph, job, content, step):
    """Create one draft and read it back. `step` records how far it got."""
    box = f"/users/{graph.mailboxes[job['mailbox']]}/messages"

    step[0] = "create"
    if job["mode"] == "new":
        _, msg = graph.call("POST", box, {
            "subject": content["subject"],
            "body": {"contentType": "HTML", "content": content["html_body"]},
            "toRecipients": _recipients(job["to"]), "ccRecipients": _recipients(job["cc"])})
    else:
        source = _check_reply_id(job["reply_to_message_id"])
        _, msg = graph.call("POST", f"{box}/{source}/{MODES[job['mode']]}", {})
    if not msg or not msg.get("id"):
        raise RuntimeError("no draft id returned")
    draft = f"{box}/{msg['id']}"
    job["partial_id"] = msg["id"]
    _save(job)

    if job["mode"] != "new":
        step[0] = "patch"
        _, now = graph.call("GET", draft + "?$select=body,isDraft")
        if not now or not now.get("isDraft"):
            raise RuntimeError("reply did not read back as a draft")
        patch = {"body": {"contentType": "HTML",
                          "content": _with_reply_text(content["html_body"], now["body"]["content"])}}
        if content["subject"]:
            patch["subject"] = content["subject"]
        if job["to"]:
            patch["toRecipients"] = _recipients(job["to"])
        if job["cc"]:
            patch["ccRecipients"] = _recipients(job["cc"])
        if graph.call("PATCH", draft, patch)[1] is None:
            raise RuntimeError("draft not found on update")

    step[0] = "attach"
    for a in content["attachments"]:
        _, added = graph.call("POST", draft + "/attachments", {
            "@odata.type": "#microsoft.graph.fileAttachment", "name": a["name"],
            "contentType": a["content_type"], "contentBytes": a["content"]})
        if added is None:
            raise RuntimeError("draft not found on attach")

    step[0] = "readback"
    _, back = graph.call("GET", draft + "?$select=id,isDraft,subject,body")
    _, files = graph.call("GET", draft + "/attachments?$select=name,isInline")
    attached = [f for f in (files or {}).get("value", []) if not f.get("isInline")]
    if not back or not back.get("isDraft"):
        raise RuntimeError("not a draft")
    if content["subject"] and (back.get("subject") or "").strip() != content["subject"].strip():
        raise RuntimeError("subject differs")
    if not ((back.get("body") or {}).get("content") or "").strip():
        raise RuntimeError("body is empty")
    if len(attached) != len(content["attachments"]):
        raise RuntimeError("attachment count differs")
    return msg["id"]


def _finish(job, message_id, already_sent=False, status="done"):
    """Keep only what --status needs; the text and files are in the draft now."""
    job.update(status=status, message_id=message_id, already_sent=already_sent,
               done_at=datetime.now(timezone.utc).isoformat())
    for field in ("partial_id", "error", "html_body", "attachments", "subject", "to", "cc",
                  "items", "html_intro", "html_outro", "conversation_id", "original_received"):
        job.pop(field, None)
    _save(job)


def _process(graph, job):
    """Returns "done", "all_sent", "replied", "failed" or "skipped" (out of tries)."""
    if job.get("tries", 0) >= MAX_TRIES:
        if job["status"] != "failed":           # a run died on the last try
            job.update(status="failed", error=job.get("error") or "Interrupted")
            _save(job)
        return "skipped"
    job["tries"] = job.get("tries", 0) + 1
    _save(job)

    step = ["cleanup"]
    try:
        if job["mailbox"] not in graph.mailboxes:
            raise PermissionError("mailbox not allowed")
        if job.get("partial_id"):
            found = _discard_partial(graph, job)
            if found == "sent":
                _finish(job, job["partial_id"], already_sent=True)
                return "done"
            if found == "gone":
                # Sent or deleted by hand. Making another could duplicate a
                # sent message, so stop here.
                job.update(status="failed", tries=MAX_TRIES, error="EarlierDraftGone")
                _save(job)
                return "failed"
        if job["mode"] != "new" and job.get("skip_if_replied", True):
            step[0] = "repliedcheck"
            if _already_replied(graph, job):
                _finish(job, None, status="skipped_already_replied")
                return "replied"
        if "items" in job:
            step[0] = "sentcheck"
            found = _found_tokens(graph, job)
            job["dropped_tokens"] = [i["token"] for i in job["items"] if i["token"] in found]
            job["skipped_count"] = len(job["dropped_tokens"])
            job["kept_count"] = len(job["items"]) - job["skipped_count"]
            if not job["kept_count"]:
                _finish(job, None, status="skipped_all_sent")
                return "all_sent"
        _finish(job, _create(graph, job, _compose(job), step))
        return "done"
    except Exception as e:                       # flag and continue
        job.update(status="failed", error=f"{type(e).__name__} at {step[0]}")
        print(f"job failed: {job['error']}")
        if job.get("partial_id"):
            try:
                _discard_partial(graph, job)
            except Exception as cleanup:
                print(f"cleanup failed: {type(cleanup).__name__}")
        _save(job)
        return "failed"


def deliver():
    names = _pending_names()
    jobs = [j for j in (db.load_state(n, {}) for n in names) if j]
    tally = {"done": 0, "all_sent": 0, "replied": 0, "failed": 0, "skipped": 0}
    if jobs:
        graph = Graph()
        for job in jobs:
            tally[_process(graph, job)] += 1
    print(f"{tally['done']} draft(s) created, {tally['failed']} failed, "
          f"{tally['skipped']} out of tries, {tally['all_sent']} job(s) already sent in full, "
          f"{tally['replied']} already replied to, "
          f"{sum(j.get('skipped_count', 0) for j in jobs)} item(s) skipped as already sent")
    return 1 if tally["failed"] else 0


if os.environ.get("GITHUB_ACTIONS"):
    # An error message can quote job details; on the public log show only where it broke.
    import traceback

    def _quiet_hook(etype, value, tb):
        print("ERROR " + etype.__name__ + " at " + " > ".join(
            f"{f.name}:{f.lineno}" for f in traceback.extract_tb(tb)), file=sys.stderr)
    sys.excepthook = _quiet_hook


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--queue", metavar="JSON_FILE", help="draft job to queue (local use)")
    ap.add_argument("--no-dispatch", action="store_true", help="queue without starting the workflow")
    ap.add_argument("--status", metavar="ID", help="show a job's state")
    a = ap.parse_args()
    if a.queue:
        sys.exit(queue(a.queue, dispatch=not a.no_dispatch))
    if a.status:
        sys.exit(status(a.status))
    with db.track("fw-draft-outbox"):
        sys.exit(deliver())
