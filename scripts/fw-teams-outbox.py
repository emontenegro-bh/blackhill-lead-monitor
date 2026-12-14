#!/usr/bin/env python3
"""FW Teams outbox: lets a local Claude session post to the FW Teams channel.

The Teams webhook URL lives only in GitHub secrets, so a session on the Mac
cannot post directly. It queues the message in Supabase (private, so no job
details land in this public repo or in workflow inputs) and dispatches the
fw-teams-outbox workflow, which posts every queued message and clears them.

  python3 fw-teams-outbox.py --queue "text" [--mention]   # local: queue + dispatch
  python3 fw-teams-outbox.py                              # CI: deliver the queue
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402

KEY = "fw-teams-outbox"
WEBHOOK = os.environ.get("FW_TEAMS_WEBHOOK_URL", "").strip()
EVELIN = {"id": "evelin@blackhilltx.com", "name": "Evelin Montenegro"}


def card(text, mention):
    body = [{"type": "TextBlock", "text": t, "wrap": True} for t in text.split("\n") if t.strip()]
    c = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
         "version": "1.4", "body": body}
    if mention:
        tag = f"<at>{EVELIN['name']}</at>"
        body.insert(0, {"type": "TextBlock", "text": tag, "wrap": True})
        c["msteams"] = {"entities": [{"type": "mention", "text": tag, "mentioned": EVELIN}]}
    return c


def post(c):
    payload = {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "content": c}]}
    req = urllib.request.Request(WEBHOOK, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return 200 <= r.status < 300


def queue(text, mention):
    st = db.load_state(KEY, {"messages": []})
    st.setdefault("messages", []).append(
        {"text": text, "mention": mention, "queued_at": datetime.now(timezone.utc).isoformat()})
    db.save_state(KEY, st)
    r = subprocess.run(["gh", "workflow", "run", "fw-teams-outbox.yml",
                        "-R", "emontenegro-bh/blackhill-lead-monitor"], capture_output=True, text=True)
    print("queued; dispatch", "ok" if r.returncode == 0 else f"FAILED: {r.stderr.strip()}")
    return r.returncode


def deliver():
    if not WEBHOOK:
        raise SystemExit("FW_TEAMS_WEBHOOK_URL not set")
    st = db.load_state(KEY, {"messages": []})
    msgs, left = st.get("messages", []), []
    for m in msgs:
        try:
            ok = post(card(m["text"], m.get("mention")))
        except Exception as e:                       # flag and continue
            print(f"post failed: {type(e).__name__}: {e}")
            ok = False
        if not ok:
            left.append(m)
    db.save_state(KEY, {"messages": left})
    print(f"{len(msgs) - len(left)} posted, {len(left)} left in the outbox")
    return 1 if left else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--queue", help="message text to queue (local use)")
    ap.add_argument("--mention", action="store_true", help="@mention Evelin")
    a = ap.parse_args()
    with db.track("fw-teams-outbox"):
        rc = queue(a.queue, a.mention) if a.queue else deliver()
    sys.exit(rc or 0)
