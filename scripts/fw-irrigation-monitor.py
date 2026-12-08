#!/usr/bin/env python3
"""Fort Worth Water irrigation quote requests -> Teams card.

Fort Worth Water's Field Operations Division sends Black Hill irrigation
repair work through the irrigation@blackhilltx.com shared mailbox. Each job
produces roughly four emails, only one of which is a new job:

  1. QUOTE REQUEST  "Please see below ... and provide a quote", with a
                    MAXIMO P.O. line and the Maximo dispatch quoted beneath.
                    This is the only one worth a card.
  2. PO ISSUED      "Here's your PO Information: PO #: 45747". Authorisation
                    to actually do the work. Posted as a REPLY to the card.
  3. "WILL NOTE / when replying please reply to all"  from a supervisor,
                    fires about a minute after most requests. No content.
  4. "PO noted"     two words, from a different supervisor.

Between 2026-09-29 and 2026-10-08 the mailbox held 55 messages covering 13
actual jobs, nine of which arrived in one afternoon. Carlos spent most of
2026-10-08 asking Fort Worth which emails were duplicates.

THE DEDUPE KEY IS THE WORK ORDER NUMBER FROM THE BODY

Not the subject, and not the Outlook conversation. On 2026-10-07 Alicia Payne
sent a quote request whose subject read "5149 GADSEN AVE / Work Order
26-105133" while its body read "6A-80241 - 5828 JAPONICA ST - WO# 26-104493".
Five minutes later a "CORRECTION----" email carried the real Gadsden job. A
subject-keyed monitor would have raised a card for a job that did not exist
and missed one that did. A thread-keyed monitor would have swallowed the
correction, because the new job arrived inside a thread that had already
fired. The body WO# was correct on all 13.

Addresses are not a key either: the same street appears as "GADSEN" and
"Gadsden", and "Warm Springs Trl" as "Warm SPrings Trl".

WHERE THE PARTS COME FROM

Evelin needs the materials list, because it goes straight into the proposal.
It is never in the Fort Worth staffer's own note -- that is only ever "provide
a quote" plus the address line. It is in the Maximo dispatch quoted
underneath, phrased a different way every time:

  "Plumber needs 4 feet soaker hose & couplings"
  "Said plumber needs (1) 1-1/2 inch Connector"   (plus a damaged 3/4" soaker hose)
  "need routine plumber to repair 8 feet of 1" pvc irrigation line, pvc to
   pvc coupling and a sprinkler head"
  "Plumber needs 8 feet 1" PVC & (2) couplings"

A regex over that would break the first time someone writes it differently,
so Claude extracts it. Both halves matter: at 16000 Rein Ave the crew damaged
a 3/4" soaker hose AND the plumber needs a 1-1/2" connector, and the proposal
needs both lines.

WHAT IS DELIBERATELY NOT ON THE CARD

Work order number, Maximo PO number, damage cause and crew initials. Evelin
asked for address and parts only (2026-10-10). The WO# is still parsed and
stored, because it is the dedupe key and the join between a request and its
later PO, but it is not displayed.

WHY THE PO IS NOT A THREADED REPLY

It should be, and it is not, for a licensing reason. Replying under a card
needs that card's Teams message id; the only way to get the id back is Power
Automate's "Response" action; and Response belongs to the Request connector,
which is premium. Checked in the tenant on 2026-10-10: the HTTP trigger, the
HTTP action and Response all carry the premium badge, while the Microsoft
Teams Webhook trigger and the Teams "post card" action are free. Black Hill
has no active Premium licence -- the portal shows "Your premium flows are
turned off" -- so the PO posts as its own one-line message instead.

If a Premium licence is ever bought, the upgrade is: swap the trigger for
"When an HTTP request is received", add a Response action returning the
posted message id, store that id per work order, and send it back as
replyToId. Nothing else here changes.

Usage:
  python scripts/fw-irrigation-monitor.py
  python scripts/fw-irrigation-monitor.py --dry-run   # parse + print, no post
  python scripts/fw-irrigation-monitor.py --test      # check mailbox access
"""

import html as html_mod
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db

import msal

DRY_RUN = "--dry-run" in sys.argv
TEST_MODE = "--test" in sys.argv

CONFIG_DIR = os.path.expanduser("~/.config/lead-monitor")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
CLOUD_MODE = bool(os.environ.get("MS_CLIENT_ID"))

SCRIPT_NAME = "fw-irrigation-monitor"
MAILBOX = os.environ.get("FW_IRRIGATION_MAILBOX", "irrigation@blackhilltx.com")

# Only Fort Worth sends work here. Anything from our own domain is Carlos or
# Evelin talking in the thread, never a new job.
SENDER_DOMAIN = "fortworthtexas.gov"

# 24 hours, matching lead-monitor.py. The cron runs every 15 minutes, so the
# window is enormous overlap on purpose: a run that fails or a GitHub Actions
# outage must not lose a job permanently, and db.is_processed() makes
# re-reading the same message free.
def _int_env(name, default):
    """int() an env var, treating blank or junk as unset.

    An unfilled workflow_dispatch input arrives as an EMPTY STRING, not as
    an absent variable, so os.environ.get(name, default) returns "" and
    int("") raises. That would fail the run before it read a single email,
    for the sake of an optional box nobody typed in.
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        # print(), not log(): this runs at import time, before log() is
        # defined further down the module.
        print(f"WARNING: {name}={raw!r} is not a number, using {default}",
              flush=True)
        return default


LOOKBACK_MINUTES = _int_env("FW_LOOKBACK_MINUTES", 1440)
MAX_MESSAGES = _int_env("FW_MAX_MESSAGES", 100)

# Work orders are "26-105267": a two-digit fiscal year, a dash, five or six
# digits. Seen as "WO# 26-105267", "WO#26-106087", "WO # 26-91610",
# "Work Order 26-104322" and "Work Order #: 26-104493".
WO_RE = re.compile(r"\b(\d{2}-\d{5,6})\b")

# "MAXIMO P.O.#: 6A-80222 - 7704 SHORTHORN WAY - WO# 26-105267". The dash
# before the address is an en dash in Alicia's template and a plain hyphen in
# Patricia's, and Patricia sometimes uses runs of spaces instead.
MAXIMO_RE = re.compile(
    r"MAXIMO\s*P\.?O\.?\s*#?\s*:?\s*"          # label
    r"(?P<maximo>6A-\d+)\s*"                    # 6A-80222
    r"[-–—\s]+"                       # separator
    r"(?P<address>.+?)\s*"                      # 7704 SHORTHORN WAY
    r"[-–—\s]+"
    # The "WO#" label is OPTIONAL. Patricia writes the line without it --
    # "MAXIMO P.O.#: 6A-80115   1280 HWY 114 RD   26-93844" -- which used to
    # fail the whole match, so the address fell back to the subject and came
    # out as "1280 HWY 114 RD 641M" with the grid reference attached.
    r"(?:(?:WO|Work\s*Order)\s*#?\s*:?\s*)?(?P<wo>\d{2}-\d{5,6})",
    re.IGNORECASE | re.DOTALL,
)

# "PO #: 45747", "PO #45667", "PO#: 45740", and "PO: 45958" with no "#"
# (2026-10-16), which the "#"-only pattern classified as noise, so
# that PO never posted and the job sat looking unapproved. Distinct from the
# Maximo number ("MAXIMO P.O.#: 6A-80431"), which is the internal
# requisition; this is the financial PO that authorises the work.
PO_RE = re.compile(r"\bPO\s*(?:#\s*:?|:)\s*(\d{4,6})\b", re.IGNORECASE)

# PO emails sandwich the address between the PO number and the work order:
#   "PO #: 45740 / 16000 Rein Ave / Work Order 26-109588"
#   "PO #: 45661 / 10000 HAVERSHAM DR / WO # 26-91610"
#   "PO #45667 1280 HWY 114 RD WO 26-93844"
# Needed because Patricia sometimes sends the PO as a reply on OUR proposal
# thread, where the subject is "Proposal for your review #3804 ..." and the
# subject fallback would put our own subject line on the card.
PO_ADDRESS_RE = re.compile(
    r"\bPO\s*(?:#\s*:?|:)\s*\d{4,6}\b\s*"
    r"(?P<address>.+?)\s*"
    r"(?:Work\s*Order|WO)\s*#?\s*:?\s*\d{2}-\d{5,6}",
    re.IGNORECASE | re.DOTALL,
)

QUOTE_MARKER = "provide a quote"
# Matched against lowercased text with curly apostrophes straightened (see
# classify). 2026-11-24: "Here’s the PO info:" (curly apostrophe, "the" not
# "your") matched none of the older phrasings, was filed as noise, and the PO
# never posted. "po info" covers "PO info" and "PO information" either way.
PO_MARKERS = ("your po information", "here's your po", "here is your po",
              "below for your po", "your po number", "po info",
              "here's the po", "here is the po")

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
# Haiku is plenty for pulling a parts list out of two sentences, and this runs
# on every request. Same model the WhatConverts spam check uses.
PARTS_MODEL = os.environ.get("FW_PARTS_MODEL", "claude-haiku-4-5-20251001")

TEAMS_WEBHOOK_URL = os.environ.get("FW_TEAMS_WEBHOOK_URL", "").strip()


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------- Graph ---

def load_ms_config():
    if CLOUD_MODE:
        return {
            "client_id": os.environ["MS_CLIENT_ID"],
            "tenant_id": os.environ["MS_TENANT_ID"],
            "client_secret": os.environ["MS_CLIENT_SECRET"],
        }
    with open(CONFIG_FILE) as f:
        ms = json.load(f)["microsoft"]
    return {"client_id": ms["client_id"], "tenant_id": ms["tenant_id"],
            "client_secret": ms["client_secret"]}


def get_token():
    ms = load_ms_config()
    app = msal.ConfidentialClientApplication(
        ms["client_id"],
        authority=f"https://login.microsoftonline.com/{ms['tenant_id']}",
        client_credential=ms["client_secret"],
    )
    result = app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
    if "access_token" not in result:
        raise RuntimeError(f"Graph auth failed: {result.get('error_description', result)}")
    return result["access_token"]


def graph_get(token, url):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            if e.code in (429,) or 500 <= e.code < 600:
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
            raise RuntimeError(f"Graph {e.code}: {body}")
        except Exception:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    return None


# $expand with an explicit $select on attachments keeps contentBytes out of
# the response. Without the inner $select Graph inlines every attachment as
# base64, and these carry 4-5 MB job photos.
_FULL_FIELDS = ("$select=id,subject,from,receivedDateTime,body,hasAttachments,webLink"
                "&$expand=attachments($select=id,name,contentType,isInline,size)")


def fetch_recent(token):
    """Envelopes only: who sent what, when, within the lookback window.

    Deliberately omits body and attachments. The lookback is 24 hours and the
    cadence is every couple of minutes, so this query ran 720 times a day
    pulling the same full message bodies to discover nothing new. Graph took
    longer than the 30s read timeout on roughly a quarter of those runs
    (2026-11-12), and three retries later the run died. Bodies now come from
    fetch_full() for the handful of messages that are actually new.
    """
    since = datetime.now(timezone.utc).timestamp() - LOOKBACK_MINUTES * 60
    since_iso = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = (
        f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages"
        f"?$filter=receivedDateTime%20ge%20{since_iso}"
        f"&$select=id,subject,from,receivedDateTime,hasAttachments,webLink"
        f"&$orderby=receivedDateTime%20desc"
        f"&$top={MAX_MESSAGES}"
    )
    return (graph_get(token, url) or {}).get("value", [])


# Evelin, 2026-11-24: keep the irrigation inbox to the last two weeks. Older
# messages move to the mailbox's Archive folder (reversible, nothing deleted).
# Safe for this monitor and the tracker: both read /messages across every
# folder, not the Inbox alone.
ARCHIVE_AFTER_DAYS = _int_env("FW_ARCHIVE_AFTER_DAYS", 14)


def archive_old_inbox(token):
    """Move Inbox messages older than ARCHIVE_AFTER_DAYS to Archive.
    Returns how many moved. Flag-and-continue per message."""
    cutoff = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - ARCHIVE_AFTER_DAYS * 86400, timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = (f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/mailFolders/inbox/messages"
           f"?$filter=receivedDateTime%20lt%20{cutoff}&$select=id,subject&$top=100")
    moved = 0
    for _ in range(20):  # at most 2,000 per run; the rest goes next day
        batch = (graph_get(token, url) or {}).get("value", [])
        if not batch:
            break
        for m in batch:
            req = urllib.request.Request(
                f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages/{m['id']}/move",
                data=json.dumps({"destinationId": "archive"}).encode(), method="POST",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=45):
                    moved += 1
            except Exception as e:
                log(f"  archive failed for '{(m.get('subject') or '')[:60]}': {e}")
                return moved
    return moved


# Evelin, 2026-12-08: archive handled mail without being asked, so the inbox
# holds only what still needs a reply. A message in the Inbox is handled when
#   - we sent it (our own copy, or an internal note),
#   - it is a quote request this monitor has already processed (the job now
#     lives in Aspire, the Teams card and the tracker; PO emails stay),
#   - it is a "PO noted" acknowledgement, or
#   - someone at Black Hill replied in the same conversation after it arrived,
#   - or Black Hill wrote later about the same job in any thread (see followed_up).
# Anything else, a City question nobody has answered, stays in the Inbox.
# Moving to Archive is reversible; the monitor and tracker read every folder.
OUR_DOMAIN = "blackhilltx.com"
HANDLED_SWEEP_MINUTES = _int_env("FW_HANDLED_SWEEP_MINUTES", 30)
_ACK_RE = re.compile(r"^\s*po noted\b", re.IGNORECASE)


def _sender(m):
    return (((m.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()


def _move_to_archive(token, msg_id):
    req = urllib.request.Request(
        f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages/{msg_id}/move",
        data=json.dumps({"destinationId": "archive"}).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=45):
        pass


_STREET_RE = re.compile(r"\b(\d{3,6})\s+([A-Za-z]{3,})")


def job_keys(m):
    """Work order numbers and house-number + street-word keys a message names."""
    text = f"{m.get('subject') or ''} {m.get('bodyPreview') or ''}"
    keys = {w for w in WO_RE.findall(text)}
    keys |= {f"{n} {st.lower()}" for n, st in _STREET_RE.findall(m.get("subject") or "")}
    return keys


def followed_up(m, ours):
    """Evelin, 2026-12-08: a City note that never got a reply in its own thread
    is still handled once the job moved forward, i.e. Black Hill wrote later
    about the same work order or address in any thread. A note that names no
    job (a list, a general question) is handled once Black Hill wrote to its
    sender afterwards."""
    got = m.get("receivedDateTime") or ""
    later = [o for o in ours if (o.get("receivedDateTime") or "") > got]
    keys = job_keys(m)
    if keys:
        for o in later:
            text = f"{o.get('subject') or ''} {o.get('bodyPreview') or ''}".lower()
            if any(k.lower() in text for k in keys):
                return True
        return False
    who = _sender(m)
    return any(who in [((r.get("emailAddress") or {}).get("address") or "").lower()
                       for r in (o.get("toRecipients") or []) + (o.get("ccRecipients") or [])]
               for o in later)


def handled_reason(m, conversation, processed, ours=()):
    """Why an Inbox message counts as handled, or None to leave it."""
    if _sender(m).endswith(OUR_DOMAIN):
        return "ours"
    preview = m.get("bodyPreview") or ""
    if _ACK_RE.match(preview):
        return "acknowledgement"
    # Quote requests only. A PO email stays until Black Hill follows up on the
    # job (PO entered, repair scheduled): Evelin watches the Inbox for POs, and
    # archiving the Dorothy PO minutes after it arrived hid it (2026-12-08).
    if m.get("id") in processed and classify(preview) == "quote":
        return "processed"
    got = m.get("receivedDateTime") or ""
    if any(_sender(c).endswith(OUR_DOMAIN) and (c.get("receivedDateTime") or "") > got
           for c in conversation):
        return "replied"
    if ours and followed_up(m, ours):
        return "followed up"
    return None


def archive_handled(token):
    """Move handled Inbox messages to Archive. Returns {reason: count}.
    Flag-and-continue per message."""
    url = (f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/mailFolders/inbox/messages"
           f"?$select=id,from,receivedDateTime,conversationId,bodyPreview,subject&$top=100")
    inbox = []
    for _ in range(10):
        page = graph_get(token, url) or {}
        inbox += page.get("value", [])
        url = page.get("@odata.nextLink")
        if not url:
            break
    fw_ids = [m["id"] for m in inbox if _sender(m).endswith(SENDER_DOMAIN)]
    unprocessed = set(db.filter_unprocessed(SCRIPT_NAME, fw_ids)) if fw_ids else set()
    processed = set(fw_ids) - unprocessed
    # Everything Black Hill sent or copied here in the last 45 days, any folder.
    since = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - 45 * 86400,
                                   timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = (f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages"
           f"?$filter=receivedDateTime%20ge%20{since}"
           f"&$select=from,subject,body,toRecipients,ccRecipients,receivedDateTime&$top=50")
    ours = []
    for _ in range(40):
        page = graph_get(token, url) or {}
        for o in page.get("value", []):
            if _sender(o).endswith(OUR_DOMAIN):
                # Match on the whole email: the 255-character preview cuts
                # off the job list in a multi-job completion email.
                o["bodyPreview"] = html_to_text((o.pop("body", None) or {}).get("content", ""))
                ours.append(o)
        url = page.get("@odata.nextLink")
        if not url:
            break
    convs = {}
    moved = {}
    for m in inbox:
        cid = m.get("conversationId")
        if cid and cid not in convs and not _sender(m).endswith(OUR_DOMAIN):
            q = urllib.parse.quote(f"conversationId eq '{cid}'")
            try:
                convs[cid] = (graph_get(token,
                    f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages"
                    f"?$filter={q}&$select=from,receivedDateTime&$top=50") or {}).get("value", [])
            except Exception as e:
                log(f"  conversation lookup failed for '{(m.get('subject') or '')[:60]}': {e}")
                convs[cid] = []
        why = handled_reason(m, convs.get(cid, []), processed, ours)
        if not why:
            continue
        try:
            _move_to_archive(token, m["id"])
            moved[why] = moved.get(why, 0) + 1
        except Exception as e:
            log(f"  archive failed for '{(m.get('subject') or '')[:60]}': {e}")
    return moved


def fetch_full(token, msg_id):
    """One message with its body and attachment metadata."""
    url = (f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages/{msg_id}"
           f"?{_FULL_FIELDS}")
    return graph_get(token, url)


def count_photos(msg):
    """Job photos only.

    Every Fort Worth email carries image001.png and image002.png inline: the
    city logo and a social icon in the signature. Counting those would report
    "2 photos" on a request that has none.
    """
    n = 0
    for att in msg.get("attachments") or []:
        if att.get("isInline"):
            continue
        name = (att.get("name") or "").lower()
        ctype = (att.get("contentType") or "").lower()
        # Maximo saves photos as .jpeg but serves them as
        # application/octet-stream, so the extension is the reliable test.
        if ctype.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".heic")):
            n += 1
    return n


# ---------------------------------------------------------- Parsing ---

def html_to_text(content):
    """Flatten a Graph HTML body to text.

    Outlook puts a copy of the Maximo dispatch in a hidden preview div
    (display:none, white text, 1px line-height) and then repeats it visibly.
    Stripping tags naively yields the parts list twice, which then reaches
    Claude as a doubled prompt. Drop display:none blocks first.
    """
    text = re.sub(r"<div[^>]*display:\s*none[^>]*>.*?</div>", " ", content,
                  flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text,
                  flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    text = text.replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


# A quoted reply history starts at one of these. Everything below is an
# older message and says nothing about what THIS email is.
# What actually marks the start of a quoted Outlook reply is a "From:" line
# immediately followed by "Sent:" (or "Date:"), NOT an email address. Two
# earlier versions keyed on the address and both failed on live mail:
# Outlook frequently writes the header as a bare "From: Payne, Alicia" with
# the address only on the To: line below, so nothing was ever cut and every
# PO email still read as a quote request.
REPLY_CUT_RE = re.compile(
    r"^[ \t]*From:[ \t].*\n[ \t]*(?:Sent|Date):[ \t]"   # Outlook header block
    r"|^[ \t]*From:[ \t].*@"                            # From line with an address
    r"|^[ \t]*-{3,}[ \t]*Original Message"
    r"|^[ \t]*_{10,}[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def top_of_message(text):
    """Return only the newly written part, above any quoted history.

    THIS IS LOAD-BEARING FOR CLASSIFICATION. Fort Worth replies inside the
    same thread, so a PO email carries the original quote request quoted
    underneath -- including the words "provide a quote". Classifying on the
    whole body therefore called every PO email a quote request. Caught on
    2026-10-10 running --test over 20 days of the live mailbox: six PO and
    clarification emails came back as [quote], which would have meant the
    PO note never posted for any job.

    Fixture tests missed it because the fixtures were built from the part
    of each body worth reading, without the thread history real mail drags
    along.
    """
    m = REPLY_CUT_RE.search(text)
    return text[:m.start()].strip() if m else text.strip()


def classify(text):
    """Return 'quote', 'po' or None.

    Takes the TOP of the message only; see top_of_message(). Checked in
    that order: a quote request carries the Maximo requisition and no
    financial PO, and a PO email carries the financial PO and does not ask
    for a quote.
    """
    low = top_of_message(text).lower().replace("\u2019", "'").replace("\u2018", "'")
    if QUOTE_MARKER in low:
        return "quote"
    if any(m in low for m in PO_MARKERS) and PO_RE.search(low):
        return "po"
    return None


def split_maximo_block(text):
    """Return (staffer_note, maximo_dispatch).

    Everything from the quoted 'From: donotreply@emaximo.com' header down is
    the Maximo dispatch, which is where the parts live. If the header is
    missing (Patricia occasionally forwards without it) the whole body is
    returned as the dispatch so extraction still has something to read.
    """
    m = re.search(r"From:\s*donotreply@emaximo\.com", text, re.IGNORECASE)
    if not m:
        return text, text
    return text[:m.start()].strip(), text[m.start():].strip()


def sender_name(msg):
    """Readable name of the Fort Worth staffer who sent the request.

    Graph gives "Payne, Alicia"; the card reads better as "Alicia Payne".
    Falls back to the address, then to a placeholder, because the sender
    line should never render as an empty row.
    """
    frm = (msg.get("from") or {}).get("emailAddress") or {}
    name = (frm.get("name") or "").strip()
    if name:
        if "," in name:
            last, _, first = name.partition(",")
            name = f"{first.strip()} {last.strip()}".strip()
        return name
    return (frm.get("address") or "Fort Worth Water").strip()


# Lines of the Maximo header block, and the sign-off the dispatcher adds.
# Dropped from the detail because they say nothing about the job.
_DISPATCH_NOISE = re.compile(
    r"^\s*(?:From|Sent|To|Cc|Bcc|Subject)\s*:",
    re.IGNORECASE,
)


def dispatch_detail(dispatch_text, limit=1400):
    """The Maximo work order as readable lines for the card.

    Maximo sends the same content twice: one run-on paragraph, then the
    same facts again split line by line. Showing both doubles the card and
    reads like a stutter, so the run-on summary is dropped in favour of the
    broken-out version, which is the legible one.

    A line is treated as that summary when it CONTAINS two or more of the
    other lines verbatim. Nothing else about the text is assumed, so a work
    order that happens not to repeat itself passes through untouched.
    """
    lines = []
    for raw in dispatch_text.splitlines():
        line = " ".join(raw.split())
        if not line or _DISPATCH_NOISE.match(line):
            continue
        lines.append(line)

    # Drop exact repeats, keeping first appearance.
    seen, unique = set(), []
    for line in lines:
        key = re.sub(r"[^a-z0-9]+", "", line.lower())
        if key and key not in seen:
            seen.add(key)
            unique.append(line)

    def is_summary(candidate):
        key = re.sub(r"[^a-z0-9]+", "", candidate.lower())
        contained = 0
        for other in unique:
            if other is candidate:
                continue
            okey = re.sub(r"[^a-z0-9]+", "", other.lower())
            if len(okey) >= 15 and okey in key:
                contained += 1
                if contained >= 2:
                    return True
        return False

    kept = [l for l in unique if not is_summary(l)]
    if not kept:
        kept = unique

    out = "\n\n".join(kept)
    return out[:limit].rstrip() + ("..." if len(out) > limit else "")


def parse_address(text, subject):
    """Address from the MAXIMO line, falling back to the subject.

    The MAXIMO line is authoritative. It was wrong exactly once, on the
    2026-10-07 Japonica/Gadsden mixup, and on that occasion the SUBJECT was
    the wrong one -- the body matched its own WO#.
    """
    m = MAXIMO_RE.search(text)
    if m:
        addr = " ".join(m.group("address").split())
        if addr:
            return addr
    # Fall back to the subject: "... at 16000 Rein Ave (640R)", "RTN PLUMBER
    # @ 8941 MOSSY CREEK LN (104T)", "Routine Plumber  10420 Patron Trail
    # Work Order 26-102794".
    s = re.sub(r"^((RE|FW|Fw|Re)\s*:\s*)+", "", subject or "").strip()
    s = re.sub(r"CORRECTION-*\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(work\s*order|WO)\s*#?\s*:?\s*\d{2}-\d{5,6}", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"(?i)\b(routine plumber( request)?|rtn plumber( req)?|need(ed)?|emg plumber( rqt)?|plumber)\b", " ", s)
    s = re.sub(r"\(\w{1,5}\)", " ", s)           # grid refs like (640R)
    # The same reference sometimes appears bare at the end of the subject:
    # "... @1280 HWY 114 RD 641M". Only stripped on this subject-derived
    # path, never from a MAXIMO line, and only at the end, so a genuine
    # unit number mid-address is untouched.
    s = re.sub(r"\s+\d{1,3}[A-Za-z]\s*$", "", s)
    s = re.sub(r"\*[^*]*\*", " ", s)             # "*Pic Attached*"
    s = s.strip(" -–@/").strip()
    s = re.sub(r"^(at|@)\s+", "", s, flags=re.IGNORECASE)
    return " ".join(s.split()) or "(address not parsed)"


def parse_po_address(text, subject):
    """Address for a PO email, reading the PO block before the subject.

    Only used when the work order was never carded, so there is no stored
    address to prefer.
    """
    m = PO_ADDRESS_RE.search(text)
    if m:
        addr = " ".join(m.group("address").split())
        # Guard against the regex swallowing a paragraph when the address is
        # missing from the block entirely.
        if addr and len(addr) <= 60:
            return addr
    return parse_address(text, subject)


def parse_wo(text, subject):
    """Work order number, body first.

    Body over subject is the whole lesson of 2026-10-07. Inside the body the
    MAXIMO line wins over a bare match, because the quoted Maximo dispatch
    also repeats the WO# and a stray number elsewhere should not outrank the
    structured line.
    """
    m = MAXIMO_RE.search(text)
    if m:
        return m.group("wo")
    m = WO_RE.search(text)
    if m:
        return m.group(1)
    m = WO_RE.search(subject or "")
    return m.group(1) if m else None


def extract_parts(dispatch_text):
    """Ask Claude for the materials list. Returns a list of strings.

    Fails soft: if the key is missing or the call errors, the card still
    posts with the raw dispatch text, because a card with clumsy wording
    beats no card at all.
    """
    if not ANTHROPIC_KEY:
        log("  WARNING: ANTHROPIC_API_KEY not set, falling back to raw text")
        return []

    prompt = f"""Extract the irrigation materials from this City of Fort Worth
work order dispatch. These go into a repair proposal, so list every physical
part and quantity mentioned.

Include BOTH:
  - parts the crew damaged and that must be replaced
  - parts the plumber says are needed for the repair

Start every line with its quantity and size exactly as written: "4 feet
soaker hose", "(1) 1-1/2 inch connector", "8 feet of 1 inch PVC line". Never
drop a number. Do not add parts that are not mentioned. Do not include
labour, crew names, operator initials, damage cause, addresses or phone
numbers.

Dispatch:
{dispatch_text[:3000]}

Respond with one part per line, no bullets, no numbering, no preamble.
If no parts are mentioned at all, respond with exactly: NONE"""

    payload = json.dumps({
        "model": PARTS_MODEL,
        "max_tokens": 300,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={"x-api-key": ANTHROPIC_KEY,
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
        reply = (data.get("content", [{}])[0].get("text") or "").strip()
    except Exception as e:
        log(f"  WARNING: parts extraction failed ({e}), falling back to raw text")
        return []

    # NONE anywhere on its own line means no parts. Checked across all lines,
    # not just the first: when the dispatch is missing (Patricia occasionally
    # forwards without the Maximo header) the model has answered with a
    # sentence of explanation and THEN "NONE", and a startswith() check let
    # that explanation through onto the card as though it were a part.
    lines = [ln.strip() for ln in reply.splitlines() if ln.strip()]
    if any(ln.strip(" .").upper() == "NONE" for ln in lines):
        return []

    parts = []
    for line in lines:
        # Strip bullets and ordered-list markers ONLY. An earlier version
        # used ^[-*0-9.)\s]+ and silently ate the quantities: "4 feet soaker
        # hose" became "feet soaker hose". The quantity is the part of the
        # line the proposal actually needs, so a leading bare number must
        # survive; only a digit bound to a '.' or ')' counts as numbering.
        line = re.sub(r"^(?:[-*•]|\d{1,2}[.)])\s+", "", line).strip()
        if not line:
            continue
        # A part is a short noun phrase. Anything long enough to be a
        # sentence, or that reads as the model talking to us, is not a part
        # and must never reach the card.
        if len(line) > 120:
            continue
        if re.match(r"(?i)^(i |i'm|sorry|there (is|are) no|no parts|the (dispatch|message|text)\b|unfortunately)", line):
            continue
        parts.append(line)
    return parts


# ------------------------------------------------------------ Teams ---

def post_card(address, parts, photo_count, dispatch_text, web_link=None,
              requested_by=None, detail=None):
    """Post the request card. Returns True once it is on the channel.

    Layout follows the Leads Alert card: an emphasis header reading
    "New Lead: <address>", then the detail. The channel is already called
    FW Irrigation Leads, so a header repeating "FW Irrigation Request" and a
    separate Address row below it both said what the reader already knew.
    The address IS the headline for this kind of job (Evelin, 2026-10-10).

    Order is parts first, photos last: parts are what the proposal needs,
    the photo line is a reminder to act rather than something to read.
    """
    if parts:
        parts_text = "\n\n".join(f"- {p}" for p in parts)
    else:
        # No extraction: show the dispatch so Evelin can read the parts off
        # it herself rather than getting an empty card.
        parts_text = f"_Parts not parsed. From the work order:_\n\n{dispatch_text[:600]}"

    # Photos cannot be embedded: Teams caps an Adaptive Card payload at 28 KB
    # and these attachments run 0.6-4.9 MB each, so a data: URI is off by two
    # orders of magnitude. Card images must come from an anonymously
    # reachable HTTPS URL, which rules out SharePoint and OneDrive too. The
    # count plus the Open email button below is the usable version: it says
    # whether there is anything to attach to the Aspire opportunity, and
    # opens the exact email in one tap.
    if photo_count:
        photo_text = (f"**{photo_count} photo{'s' if photo_count != 1 else ''} "
                      f"attached** - add to the Aspire opportunity")
    else:
        photo_text = "_No photos attached._"

    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
            {"type": "Container", "style": "emphasis", "items": [
                {"type": "TextBlock",
                 "text": f"New Lead: {address}",
                 "weight": "Bolder", "size": "Medium", "color": "Good",
                 "wrap": True},
                # Who at Fort Worth sent it, directly under the address, so
                # a reply goes to the right person without opening the mail.
                {"type": "TextBlock",
                 "text": f"Requested by {requested_by}" if requested_by else " ",
                 "size": "Small", "isSubtle": True, "wrap": True,
                 "spacing": "None"},
            ]},
            {"type": "TextBlock", "text": "**Parts**", "spacing": "Medium"},
            {"type": "TextBlock", "text": parts_text, "wrap": True,
             "spacing": "Small"},
        ],
    }
    # The work order as Fort Worth wrote it: damage, cause, crew, customer
    # name and phone. Parts stay broken out above because they go straight
    # into the proposal; this is the context behind them.
    if detail:
        card["body"].append(
            {"type": "TextBlock", "text": "**Work order**", "spacing": "Medium"})
        card["body"].append(
            {"type": "TextBlock", "text": detail, "wrap": True,
             "size": "Small", "spacing": "Small"})
    card["body"].append(
        {"type": "TextBlock", "text": photo_text, "wrap": True,
         "size": "Small", "spacing": "Medium"})
    if web_link:
        card["actions"] = [{
            "type": "Action.OpenUrl",
            "title": "Open email" + (" (photos)" if photo_count else ""),
            "url": web_link,
        }]
    return _post(card)


def post_po_note(po_number, address):
    """Post the PO as its own one-line message. Returns True if it posted.

    NOT a reply threaded under the request card, which is what we wanted.
    Threading needs the posted card's message id, the only way to get that
    back is Power Automate's "Response" action, and Response belongs to the
    premium Request connector. Verified in the tenant on 2026-10-10: the
    HTTP trigger, the HTTP action and Response all carry the premium badge,
    while the Microsoft Teams Webhook trigger and the Teams "post card"
    action are free. Black Hill has no active Premium licence, so this is
    the free shape.

    Kept to a single line so it reads as a status update rather than a
    second card competing with the request.
    """
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [{
            "type": "TextBlock",
            "text": f"**PO #{po_number} issued** - {address} - cleared to do the work.",
            "wrap": True,
        }],
    }
    return _post(card) is not False


def _post(card):
    """POST an adaptive card to the Teams webhook flow.

    Takes the bare adaptive card and wraps it in the standard incoming
    webhook envelope here, so callers only ever build a card.

    The envelope matters: the free path is a Microsoft Teams Webhook trigger
    flow, the same kind already behind "Send webhook alerts to Leads Alert",
    and it expects {"type": "message", "attachments": [...]}. An earlier
    revision sent a flat {"card": ..., "replyToId": ...} shape for a
    hand-built flow using the premium HTTP trigger; that design is gone.

    Returns True on success. The flow answers 202 with an empty body, so
    there is nothing to read back, and no message id to thread a reply onto.
    """
    payload = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": card,
        }],
    }

    if DRY_RUN:
        log("  DRY RUN: would post to Teams")
        return True
    if not TEAMS_WEBHOOK_URL:
        log("  WARNING: FW_TEAMS_WEBHOOK_URL not set, nothing posted")
        return False

    data = json.dumps(payload).encode()
    last_err = "unknown error"
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                TEAMS_WEBHOOK_URL, data=data,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                log(f"  Teams post OK ({resp.status})")
                return True
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {detail}".strip()
            if not (e.code == 429 or 500 <= e.code < 600):
                break
        except Exception as e:
            last_err = str(e)
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Teams post failed: {last_err}")


# ------------------------------------------------------------- Main ---

# Set in main(); handle_quote needs it to download photo attachments.
GRAPH_TOKEN = None
# The Aspire opportunity is created from each new request (2026-11-24). Off
# switch for a bad day: FW_CREATE_OPPS=0.
CREATE_OPPS = os.environ.get("FW_CREATE_OPPS", "1").strip() != "0"


def _photo_attachments(msg):
    """(name, bytes) for each job photo on the email (not the inline logos)."""
    out = []
    for att in msg.get("attachments") or []:
        name = att.get("name") or ""
        if att.get("isInline") or not att.get("id"):
            continue
        if not ((att.get("contentType") or "").lower().startswith("image/")
                or name.lower().endswith((".jpg", ".jpeg", ".png", ".heic"))):
            continue
        full = graph_get(GRAPH_TOKEN, f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/messages/"
                                      f"{msg['id']}/attachments/{att['id']}")
        if full and full.get("contentBytes"):
            import base64
            out.append((name, base64.b64decode(full["contentBytes"])))
    return out


def make_opportunity(msg, subject, wo, address, dispatch, state):
    """Create (or find) the Aspire opportunity and upload the City photos.
    Returns (opp_number, emergency) or (None, emergency). Never raises."""
    import fw_opportunity as fo
    emergency = fo.is_emergency(subject, dispatch)
    opps = state.setdefault("opps", {})
    if wo in opps:
        return opps[wo].get("opp_no"), emergency
    if not CREATE_OPPS or DRY_RUN:
        return None, emergency
    try:
        api = fo.Aspire()
        found = fo.find_existing(api, wo, address)
        if found:
            log(f"  WO {wo}: opportunity #{found['OpportunityNumber']} already exists; not creating another")
            opps[wo] = {"opp_id": found["OpportunityID"], "opp_no": found["OpportunityNumber"], "existing": True}
            return found["OpportunityNumber"], emergency
        received = datetime.fromisoformat((msg.get("receivedDateTime") or "").replace("Z", "+00:00")) \
            if msg.get("receivedDateTime") else datetime.now(timezone.utc)
        lines = fo.description_lines(dispatch_detail(dispatch, limit=4000).replace("\n\n", "\n"), wo)
        opp_id, opp_no = fo.create_opportunity(api, address, lines, received, emergency)
        opps[wo] = {"opp_id": opp_id, "opp_no": opp_no}
        log(f"  WO {wo}: created opportunity #{opp_no}{' (EMERGENCY)' if emergency else ''}")
        uploaded = 0
        for name, data in _photo_attachments(msg):
            try:
                fo.upload_photo(api, opp_id, name, data)
                uploaded += 1
            except Exception as e:
                log(f"  WO {wo}: photo {name} not uploaded: {e}")
        opps[wo]["photos"] = uploaded
        log(f"  WO {wo}: {uploaded} photo(s) uploaded, visible to crew")
        fo.queue_for_finishing(db, {
            "opp_id": opp_id, "opp_no": opp_no, "address": fo.title_address(address), "wo": wo,
            "emergency": emergency, "photos": uploaded,
            "created_at": datetime.now(timezone.utc).isoformat()})
        return opp_no, emergency
    except Exception as e:
        log(f"  WO {wo}: opportunity NOT created: {e}")
        return None, emergency


def handle_quote(msg, text, state):
    subject = msg.get("subject", "")
    # Identity comes from the newly written part. The quoted history below
    # belongs to older messages in the thread and can name a different job
    # (see the 2026-10-07 Japonica/Gadsden mixup). Parts are the exception:
    # they live in the quoted Maximo dispatch, so that uses the full body.
    top = top_of_message(text)
    wo = parse_wo(top, subject)
    if not wo:
        log(f"  SKIP: no work order number in '{subject[:60]}'")
        return False

    cards = state.setdefault("cards", {})
    if wo in cards:
        log(f"  WO {wo}: already carded, skipping")
        return False

    address = parse_address(top, subject)
    _, dispatch = split_maximo_block(text)
    parts = extract_parts(dispatch)
    photos = count_photos(msg)

    log(f"  WO {wo}: {address} | {photos} photo(s) | parts: {parts or '(none extracted)'}")

    # Before the card, so the card can carry the Opp #. Failure here never
    # blocks the card: the job still gets announced and is built by hand.
    opp_no, emergency = make_opportunity(msg, subject, wo, address, dispatch, state)
    detail = dispatch_detail(dispatch)
    head = []
    if emergency:
        head.append("**EMERGENCY request**")
    if opp_no:
        head.append(f"Aspire Opp #{opp_no} created; estimate and Won to finish")
    if head:
        detail = "\n\n".join(head + [detail])

    # Record the work order ONLY once the card is actually on the channel.
    # Recording it regardless looks harmless and is not: with the webhook
    # secret missing, _post returns False without raising, the job would be
    # marked as carded, and it would then be skipped forever once the secret
    # was added. The card would never appear and nothing would say so.
    if not post_card(address, parts, photos, dispatch, msg.get("webLink"),
                     requested_by=sender_name(msg),
                     detail=detail):
        log(f"  WO {wo}: card did NOT post, leaving unrecorded so the next "
            f"run retries it")
        return False

    # The address is kept so the later PO note can name the job even when the
    # PO email arrives on a thread whose subject is one of our own proposals.
    cards[wo] = {
        "address": address,
        "carded_at": datetime.now(timezone.utc).isoformat(),
    }
    return True


def handle_po(msg, text, state):
    subject = msg.get("subject", "")
    # Top only: the quoted history carries the ORIGINAL request, whose
    # Maximo line would otherwise win over this email's own PO block.
    top = top_of_message(text)
    wo = parse_wo(top, subject)
    po_match = PO_RE.search(top)
    if not wo or not po_match:
        log(f"  SKIP: PO email missing WO# or PO# in '{subject[:60]}'")
        return False
    po_number = po_match.group(1)

    cards = state.setdefault("cards", {})
    entry = cards.get(wo)
    seen_pos = set(entry.get("pos", [])) if entry else set()
    if po_number in seen_pos:
        log(f"  WO {wo}: PO #{po_number} already posted, skipping")
        return False

    # The carded address wins: it came off the MAXIMO line on the original
    # request, which is the most reliable form of it. Falling back to the PO
    # body matters because Patricia sometimes sends the PO as a reply on one
    # of our own proposal threads, where the subject is useless.
    address = (entry or {}).get("address") or parse_po_address(top, subject)

    log(f"  WO {wo}: PO #{po_number} -> {address}")
    # Same rule as the card: only remember the PO once it is on the channel,
    # so a failed post is retried instead of silently swallowed.
    if not post_po_note(po_number, address):
        log(f"  WO {wo}: PO #{po_number} did NOT post, leaving unrecorded")
        return False

    entry = entry or {"address": address}
    entry["pos"] = sorted(seen_pos | {po_number})
    cards[wo] = entry
    return True


def main():
    log("Fort Worth irrigation monitor starting")
    if DRY_RUN:
        log("DRY RUN: no Teams posts, no state writes")

    token = get_token()
    global GRAPH_TOKEN
    GRAPH_TOKEN = token

    if TEST_MODE:
        msgs = fetch_recent(token)
        log(f"[OK] {MAILBOX} reachable, {len(msgs)} message(s) in the last "
            f"{LOOKBACK_MINUTES} minutes")
        for m in msgs[:10]:
            full = fetch_full(token, m.get("id", "")) or m
            text = html_to_text(full.get("body", {}).get("content", ""))
            kind = classify(text) or "-"
            log(f"  [{kind:5}] {m.get('subject', '')[:70]}")
        return 0

    state = db.load_state(SCRIPT_NAME, {"cards": {}}) if not DRY_RUN else {"cards": {}}
    messages = fetch_recent(token)
    log(f"{len(messages)} message(s) in the last {LOOKBACK_MINUTES} minutes")

    # Only Fort Worth sends work here; everything else in the mailbox is us
    # talking in the thread.
    from_fw = [m for m in messages
               if ((m.get("from") or {}).get("emailAddress") or {})
               .get("address", "").lower().endswith(SENDER_DOMAIN)]

    # ONE database round trip for the whole batch, not one per message.
    # The lookback is 24 hours and the cadence is every couple of minutes,
    # so the same dozen messages are re-read all day: per-message
    # db.is_processed() calls meant roughly 4,000 queries a day to learn
    # nothing. filter_unprocessed() answers the same question in one.
    if DRY_RUN:
        todo_ids = {m.get("id", "") for m in from_fw}
    else:
        todo_ids = set(db.filter_unprocessed(
            SCRIPT_NAME, [m.get("id", "") for m in from_fw if m.get("id")]))

    skipped = len(from_fw) - len(todo_ids)
    if skipped:
        log(f"{skipped} already processed, {len(todo_ids)} new")

    quotes = pos = 0
    for msg in from_fw:
        msg_id = msg.get("id", "")
        if msg_id not in todo_ids:
            continue

        # Flag-and-continue: a slow Graph response on one message must not
        # abandon the rest of the batch. Leaving it unprocessed is safe, the
        # next run picks it up.
        try:
            full = fetch_full(token, msg_id)
        except Exception as e:
            log(f"  ERROR fetching '{msg.get('subject', '')[:60]}': {e}")
            continue
        if not full:
            log(f"  ERROR fetching '{msg.get('subject', '')[:60]}': empty response")
            continue
        msg = full
        text = html_to_text(msg.get("body", {}).get("content", ""))
        kind = classify(text)
        if kind is None:
            # Supervisor "reply to all" notes, "PO noted", quote corrections.
            # 42 of the mailbox's first 55 messages. Mark them so a later run
            # does not re-read them.
            if not DRY_RUN:
                db.mark_processed(SCRIPT_NAME, [msg_id], kind="noise")
            continue

        # Flag-and-continue: one malformed email must not stop the batch.
        try:
            if kind == "quote" and handle_quote(msg, text, state):
                quotes += 1
            elif kind == "po" and handle_po(msg, text, state):
                pos += 1
        except Exception as e:
            log(f"  ERROR on '{msg.get('subject', '')[:60]}': {e}")
            continue

        if not DRY_RUN:
            db.mark_processed(SCRIPT_NAME, [msg_id], kind=kind)

    # Once a day is enough; the 2-minute cadence would otherwise re-query
    # an empty result 700 times.
    today_ct = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not DRY_RUN and state.get("archived_on") != today_ct:
        try:
            n = archive_old_inbox(token)
            log(f"Archived {n} inbox message(s) older than {ARCHIVE_AFTER_DAYS} days")
            state["archived_on"] = today_ct
            # The daily report reads these: how many moved, and when.
            state["archived_count"] = n
            state["archived_at"] = datetime.now(timezone.utc).isoformat()
            hist = [h for h in state.get("archive_log", []) if h.get("date") != today_ct]
            hist.append({"date": today_ct, "count": n, "at": state["archived_at"]})
            state["archive_log"] = hist[-30:]
        except Exception as e:
            log(f"  ERROR archiving old inbox mail: {e}")

    last = state.get("handled_sweep_at")
    due = not last or (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() \
        >= HANDLED_SWEEP_MINUTES * 60
    if not DRY_RUN and due:
        try:
            moved = archive_handled(token)
            log(f"Archived handled inbox mail: {moved or 'none'}")
            state["handled_sweep_at"] = datetime.now(timezone.utc).isoformat()
            state["handled_archived"] = moved
        except Exception as e:
            log(f"  ERROR archiving handled inbox mail: {e}")

    if not DRY_RUN:
        db.save_state(SCRIPT_NAME, state)
    log(f"Done. {quotes} new request card(s), {pos} PO update(s).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"FATAL: {e}")
        sys.exit(1)
