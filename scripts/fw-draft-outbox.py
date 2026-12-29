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
   "subject": "...",                    (required for "new")
   "to": [...], "cc": [...],            (optional; on a reply they replace the defaults)
   "html_body": "...",                  (required)
   "attachments": [{"name": "...", "path": "..."}]}

Each job is its own state row (fw-draft-outbox:<id>), so queuing a job while the
workflow is running cannot overwrite what the workflow records.
"""
import argparse
import base64
import importlib.util
import json
import mimetypes
import os
import re
import subprocess
import sys
import urllib.parse
import uuid
from datetime import datetime, timezone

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


def build_job(spec, base_dir):
    """Validate a job file and return the job to store. Raises ValueError."""
    if not isinstance(spec, dict):
        raise ValueError("job file must hold one JSON object")
    unknown = set(spec) - {"mailbox", "mode", "reply_to_message_id", "subject",
                           "to", "cc", "html_body", "attachments"}
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(sorted(unknown))}")
    mailbox, mode = spec.get("mailbox"), spec.get("mode")
    if mailbox not in MAILBOXES:
        raise ValueError(f"mailbox must be one of: {', '.join(MAILBOXES)}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of: {', '.join(MODES)}")
    body = spec.get("html_body")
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

    attachments, total = [], 0
    for item in spec.get("attachments") or []:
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
        total += len(data)
        if total > MAX_TOTAL:
            raise ValueError(f"attachments total more than {MAX_TOTAL // 1048576} MB")
        attachments.append({"name": name,
                            "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                            "content": base64.b64encode(data).decode()})

    return {"id": uuid.uuid4().hex[:12], "status": "queued", "tries": 0,
            "queued_at": datetime.now(timezone.utc).isoformat(),
            "mailbox": mailbox, "mode": mode,
            "reply_to_message_id": None if mode == "new" else _check_reply_id(spec.get("reply_to_message_id")),
            "subject": subject, "to": _addresses(spec, "to"), "cc": _addresses(spec, "cc"),
            "html_body": body, "attachments": attachments}


def queue(path, dispatch=True):
    try:
        with open(path, encoding="utf-8-sig") as f:
            job = build_job(json.load(f), os.path.dirname(os.path.abspath(path)))
    except (OSError, ValueError) as e:          # local only, so the detail is safe to show
        print(f"not queued: {e}")
        return 2
    _save(job)
    print(f"queued job {job['id']} ({len(job['attachments'])} attachment(s))")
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
    elif job.get("error"):
        line += f", last error {job['error']}"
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


def _create(graph, job, step):
    """Create one draft and read it back. `step` records how far it got."""
    box = f"/users/{graph.mailboxes[job['mailbox']]}/messages"

    step[0] = "create"
    if job["mode"] == "new":
        _, msg = graph.call("POST", box, {
            "subject": job["subject"],
            "body": {"contentType": "HTML", "content": job["html_body"]},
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
                          "content": _with_reply_text(job["html_body"], now["body"]["content"])}}
        if job["subject"]:
            patch["subject"] = job["subject"]
        if job["to"]:
            patch["toRecipients"] = _recipients(job["to"])
        if job["cc"]:
            patch["ccRecipients"] = _recipients(job["cc"])
        if graph.call("PATCH", draft, patch)[1] is None:
            raise RuntimeError("draft not found on update")

    step[0] = "attach"
    for a in job["attachments"]:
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
    if job["subject"] and (back.get("subject") or "").strip() != job["subject"].strip():
        raise RuntimeError("subject differs")
    if not ((back.get("body") or {}).get("content") or "").strip():
        raise RuntimeError("body is empty")
    if len(attached) != len(job["attachments"]):
        raise RuntimeError("attachment count differs")
    return msg["id"]


def _finish(job, message_id, already_sent=False):
    """Keep only what --status needs; the text and files are in the draft now."""
    job.update(status="done", message_id=message_id, already_sent=already_sent,
               done_at=datetime.now(timezone.utc).isoformat())
    for field in ("partial_id", "error", "html_body", "attachments", "subject", "to", "cc"):
        job.pop(field, None)
    _save(job)


def _process(graph, job):
    """Returns "done", "failed" or "skipped" (out of tries)."""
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
        _finish(job, _create(graph, job, step))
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
    tally = {"done": 0, "failed": 0, "skipped": 0}
    if jobs:
        graph = Graph()
        for job in jobs:
            tally[_process(graph, job)] += 1
    print(f"{tally['done']} draft(s) created, {tally['failed']} failed, "
          f"{tally['skipped']} out of tries")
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
