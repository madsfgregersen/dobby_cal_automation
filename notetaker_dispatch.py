#!/usr/bin/env python3
"""
Notetaker Dispatch — sends the Airspeed notetaker straight to a meeting's link
when it's about to start and the recorder isn't on the invite.

The notetaker joins automatically only when the recorder (support@dobby.io) is
on the invite. attendee_sync.py adds it to meetings Dobby people organize, but a
guest can't add people to someone else's meeting. So when an external company
invites a Dobby user to its Teams / Zoom / Meet call, nothing tells Airspeed
about it. This script closes that gap: it watches every Dobby calendar and,
just before such a meeting starts, asks Airspeed to send the notetaker to the
meeting link directly (POST /v1/call_bots).

It also covers Dobby-hosted meetings that reach their start time without
support@ on the invite — typically ones created at the last minute, since
attendee_sync.py runs on GitHub's best-effort cron (in practice only a few
times a day). Those are preview-only until the repo variable
NOTETAKER_DOBBY_HOSTED_DRY_RUN is "false".

A meeting is dispatched when, on a Dobby user's calendar, it:
  * has been accepted (or tentatively accepted) by that user, or that user
    is the host,
  * has a Teams / Zoom / Meet link, is not cancelled and not marked private,
  * has at least two people and doesn't already include the recorder,
  * doesn't contain the opt-out tag [no-notetaker] in its title or description,
  * starts between JOIN_EARLY_MIN before and JOIN_LATE_MIN after now.

Each meeting is sent once, however many colleagues are invited: the calendar
copies are marked with a private extended property (visible only on that
person's own copy) recording the start time it was sent for, so later polls
and later runs skip it — but if the meeting is moved to a new time, it gets
a fresh notetaker at the new time. The invite's
attendee list is passed along, so the recording carries real e-mail addresses
even when guests join Teams without one — which also helps airspeed_sync.py
file the summary on the right Notion page.

DRY-RUN by default: logs what it would send and changes nothing. Set DRY_RUN to
false to go live. Loops (polling every POLL_SECONDS) until RUN_SECONDS elapse,
so one run covers the whole Cloud Scheduler interval.

Logs are public (public repo), so meeting links (which carry passcodes) and
external e-mail addresses are never logged.
"""

import html
import os
import re
import sys
import time
import datetime as dt
import urllib.parse
from zoneinfo import ZoneInfo

import requests

import attendee_sync as gcal        # keyless Google auth + calendar helpers
import directory_users
from logsafe import redact   # public repo: keep logs free of personal data

# ----------------------------------------------------------------- CONFIG ---

GLYPHIC_BASE = "https://api.glyphic.ai/v1"
GLYPHIC_API_KEY = os.environ.get("GLYPHIC_API_KEY", "")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")

RECORDER_EMAIL = (os.environ.get("RECORDER_EMAIL") or "support@dobby.io").lower()
INTERNAL_DOMAINS = {"dobby.io"}
OPT_OUT_TAG = "[no-notetaker]"
MARKER_KEY = "dobbyNotetakerSentAt"     # private extended property on each copy: when sent
MARKER_START_KEY = "dobbyNotetakerSentFor"   # ...and for which start time (UTC)

JOIN_EARLY_MIN = 2       # send the notetaker up to 2 min before the start
JOIN_LATE_MIN = 10       # ...and still send it up to 10 min after the start
MIN_PARTICIPANTS = 2
POLL_SECONDS = 60
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "1680"))   # ~28 min, < the 30-min trigger
# Google's sign-in endpoint occasionally returns a 5xx or times out for a single
# request. Retry those a few times, and only count a calendar as an error (which
# fails the run) once it has been unreachable this many polls in a row — one
# missed 60s poll can't make us miss a meeting (the join window is 12 min).
TOKEN_RETRY_DELAYS = (2, 5)          # seconds between the 3 attempts
CALENDAR_FAIL_LIMIT = 3              # consecutive failed polls before it's an error

LOCAL_TZ = "Europe/Copenhagen"
ACTIVE_START_HOUR = 6    # inclusive, local time
ACTIVE_END_HOUR = 22     # exclusive, local time

DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() not in ("false", "0", "no")
# Dobby-hosted meetings without support@ (see docstring): preview until "false".
DOBBY_HOSTED_DRY_RUN = (os.environ.get("DOBBY_HOSTED_DRY_RUN", "true").strip().lower()
                        not in ("false", "0", "no"))

# Meeting links we can hand to Airspeed. Teams links other than the join links
# (e.g. "meetingOptions" in the invite footer) are deliberately not matched.
MEETING_URL_RE = re.compile(
    r"https://(?:"
    r"teams\.microsoft\.com/(?:l/meetup-join|meet)/"
    r"|teams\.live\.com/meet/"
    r"|[\w.-]*zoom\.us/(?:j|my|w)/"
    r"|meet\.google\.com/[a-z]{3}-"
    r")[^\s<>\"')\]]+",
    re.IGNORECASE,
)

# --------------------------------------------------------------- LOGGING ----

_log_lines = []


def log(msg):
    line = f"[{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] {redact(msg)}"
    print(line, flush=True)
    _log_lines.append(line)


def slack_notify(text):
    if not SLACK_WEBHOOK_URL:
        return
    try:
        requests.post(SLACK_WEBHOOK_URL, json={"text": text}, timeout=15)
    except Exception as e:
        print(f"slack notify failed: {e}", flush=True)


# ---------------------------------------------------------------- EVENTS ----

def _domain(email):
    return (email or "").lower().rsplit("@", 1)[-1]


def meeting_url(ev):
    """The join link: the conference entry point if Google parsed one, else the
    first join link found in the location or description."""
    conf = ev.get("conferenceData") or {}
    for ep in conf.get("entryPoints", []) or []:
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            return ep["uri"]
    if ev.get("hangoutLink"):
        return ev["hangoutLink"]
    for field in ("location", "description"):
        m = MEETING_URL_RE.search(html.unescape(ev.get(field) or ""))
        if m:
            return m.group(0).rstrip(".,;")
    return None


def humans(ev):
    """Invited people (no rooms/resources), without the recorder."""
    return [a for a in ev.get("attendees", []) or []
            if a.get("email") and not a.get("resource")
            and a["email"].lower() != RECORDER_EMAIL]


def event_start(ev):
    s = (ev.get("start") or {}).get("dateTime")
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def start_key(start):
    """Canonical UTC form of a start time, for the 'sent for' marker."""
    return start.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def already_sent(ev, start):
    """True if this calendar copy was already given a notetaker for THIS start
    time. A meeting moved to a new time counts as not sent."""
    private = (ev.get("extendedProperties") or {}).get("private") or {}
    sent_for = private.get(MARKER_START_KEY)
    if sent_for:
        return sent_for == start_key(start)
    sent_at = private.get(MARKER_KEY)
    if not sent_at:
        return False
    # Marker from before MARKER_START_KEY existed: it was sent for this start
    # only if it was sent around this start.
    try:
        sent = dt.datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return abs(sent - start) <= dt.timedelta(minutes=JOIN_EARLY_MIN + JOIN_LATE_MIN + 5)


def qualifies(ev, now):
    """Return the meeting link if this calendar copy should get the notetaker."""
    if ev.get("status") == "cancelled":
        return None
    if ev.get("visibility") in ("private", "confidential"):
        return None
    organizer = (ev.get("organizer") or {}).get("email", "")
    if not organizer:
        return None
    start = event_start(ev)
    if not start:
        return None                      # all-day event
    if not (start - dt.timedelta(minutes=JOIN_EARLY_MIN) <= now
            <= start + dt.timedelta(minutes=JOIN_LATE_MIN)):
        return None
    me = next((a for a in ev.get("attendees", []) or [] if a.get("self")), None)
    is_host = bool((ev.get("organizer") or {}).get("self"))
    status = me.get("responseStatus") if me else ("accepted" if is_host else None)
    if status not in ("accepted", "tentative") and not (is_host and status != "declined"):
        return None
    attendees = ev.get("attendees", []) or []
    if any((a.get("email") or "").lower() == RECORDER_EMAIL for a in attendees):
        return None                      # Airspeed already joins via the invite
    if len(humans(ev)) < MIN_PARTICIPANTS:
        return None
    text = f"{ev.get('summary') or ''}\n{ev.get('description') or ''}".lower()
    if OPT_OUT_TAG in text:
        return None
    if already_sent(ev, start):
        return None                      # already sent for this start time
    return meeting_url(ev)


def mark_sent(user, token, ev, stamp):
    """Record the dispatch on this user's own copy (private extended property;
    no notification, invisible to other guests)."""
    url = ("https://www.googleapis.com/calendar/v3/calendars/"
           f"{urllib.parse.quote(user)}/events/{urllib.parse.quote(ev['id'])}")
    private = dict(((ev.get("extendedProperties") or {}).get("private")) or {})
    private[MARKER_KEY] = stamp
    private[MARKER_START_KEY] = start_key(event_start(ev))
    gcal._g_request("PATCH", url, token, params={"sendUpdates": "none"},
                    json_body={"extendedProperties": {"private": private}})


# --------------------------------------------------------------- AIRSPEED ---

def send_notetaker(link, ev):
    """POST /v1/call_bots. Returns 'sent', 'already' (409) or raises."""
    participants = [{"name": a.get("displayName"), "email": a["email"].lower()}
                    for a in humans(ev)]
    body = {"meeting_url": link, "title": ev.get("summary") or None,
            "participants": participants}
    for attempt in range(4):
        r = requests.post(f"{GLYPHIC_BASE}/call_bots", json=body,
                          headers={"X-API-Key": GLYPHIC_API_KEY}, timeout=30)
        if r.status_code in (200, 201):
            return "sent"
        if r.status_code == 409:
            return "already"
        if r.status_code in (429, 503) or r.status_code >= 500:
            time.sleep(2 + attempt * 3)
            continue
        if r.status_code == 402:
            raise RuntimeError("Airspeed recording limit reached (402)")
        r.raise_for_status()
    raise RuntimeError(f"Airspeed call_bots kept failing (HTTP {r.status_code})")


# ------------------------------------------------------------------ USERS ---

def get_users(adc):
    """NOTETAKER_USERS (comma list) pins a subset; otherwise USER_SOURCE=directory
    covers every active Workspace user, falling back to CALENDAR_USERS."""
    pinned = [u.strip() for u in os.environ.get("NOTETAKER_USERS", "").split(",") if u.strip()]
    if pinned:
        return pinned
    manual = [u.strip() for u in os.environ.get("CALENDAR_USERS", "").split(",") if u.strip()]
    if os.environ.get("USER_SOURCE", "list").strip().lower() == "directory":
        try:
            return directory_users.list_active_users(adc)
        except Exception as e:
            log(f"WARNING: Directory discovery failed ({e}); using CALENDAR_USERS")
    return manual


# --------------------------------------------------------------- CORE LOOP ---

class TokenCache:
    def __init__(self, adc):
        self.adc, self.tokens = adc, {}

    def get(self, user):
        tok, minted = self.tokens.get(user, (None, 0))
        if not tok or time.time() - minted > 45 * 60:
            tok = mint_token_with_retry(self.adc, user)
            self.tokens[user] = (tok, time.time())
        return tok


def _transient(exc):
    """Timeouts, dropped connections and Google 5xx/429 — worth retrying.
    A 4xx (e.g. a missing delegation scope) is a real problem: don't retry."""
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    resp = getattr(exc, "response", None)
    return resp is not None and (resp.status_code == 429 or resp.status_code >= 500)


def mint_token_with_retry(adc, user):
    for delay in TOKEN_RETRY_DELAYS + (None,):
        try:
            return gcal.delegated_user_token(adc, user)
        except Exception as e:
            if delay is None or not _transient(e):
                raise
            time.sleep(delay)


def in_active_hours():
    return ACTIVE_START_HOUR <= dt.datetime.now(ZoneInfo(LOCAL_TZ)).hour < ACTIVE_END_HOUR


def poll(users, tokens, sent_links, summary, fail_streak):
    now = dt.datetime.now(dt.timezone.utc)
    t_min = (now - dt.timedelta(minutes=JOIN_LATE_MIN + 5)).isoformat()
    t_max = (now + dt.timedelta(minutes=JOIN_EARLY_MIN + 1)).isoformat()

    # Group qualifying calendar copies by meeting link + start time, so a
    # meeting several colleagues attend gets ONE notetaker, and a meeting
    # moved to a new time is a new meeting.
    groups = {}
    for user in users:
        try:
            token = tokens.get(user)
            for ev in gcal.list_events(user, token, t_min, t_max):
                link = qualifies(ev, now)
                if link:
                    key = (link, start_key(event_start(ev)))
                    groups.setdefault(key, []).append((user, token, ev))
            if fail_streak.get(user):
                log(f"calendar for {user} readable again "
                    f"after {fail_streak[user]} failed poll(s)")
            fail_streak[user] = 0
        except Exception as e:
            fail_streak[user] = fail_streak.get(user, 0) + 1
            if fail_streak[user] == CALENDAR_FAIL_LIMIT:
                log(f"ERROR reading calendar for {user} "
                    f"({CALENDAR_FAIL_LIMIT} polls in a row): {e}")
                summary["errors"] += 1
            else:
                log(f"WARNING: couldn't read calendar for {user} "
                    f"(poll {fail_streak[user]} in a row, will retry): {e}")

    for key, copies in groups.items():
        link = key[0]
        user0, _, ev0 = copies[0]
        start_local = event_start(ev0).astimezone(ZoneInfo(LOCAL_TZ)).strftime("%a %H:%M")
        host = urllib.parse.urlsplit(link).hostname or ""
        platform = ("Teams" if "teams" in host else "Zoom" if "zoom" in host
                    else "Meet" if "meet.google" in host else "video")
        organizer = ("Dobby-hosted" if _domain(ev0["organizer"]["email"]) in INTERNAL_DOMAINS
                     else "external organizer")
        where = (f"event {ev0.get('id')} {start_local} "
                 f"[{platform}, {organizer}, "
                 f"for {', '.join(sorted({u for u, _, _ in copies}))}]")
        if key in sent_links:
            continue
        dobby_hosted = _domain(ev0["organizer"]["email"]) in INTERNAL_DOMAINS
        if DRY_RUN or (dobby_hosted and DOBBY_HOSTED_DRY_RUN):
            label = "[PREVIEW Dobby-hosted]" if dobby_hosted else "[DRY-RUN]"
            log(f"{label} would send notetaker to {where}")
            sent_links.add(key)
            summary["would_send_dobby_hosted" if dobby_hosted else "would_send"] += 1
            continue
        try:
            result = send_notetaker(link, ev0)
            sent_links.add(key)
            summary["sent" if result == "sent" else "already"] += 1
            log(f"notetaker {'sent to' if result == 'sent' else 'already in'} {where}")
        except Exception as e:
            log(f"ERROR sending notetaker to {where}: {e}")
            summary["errors"] += 1
            continue
        stamp = dt.datetime.now(dt.timezone.utc).isoformat()
        for user, token, ev in copies:
            try:
                mark_sent(user, token, ev, stamp)
            except Exception as e:
                # Non-fatal: in-run dedupe (sent_links) and Airspeed's own
                # duplicate guard still apply; only a later run could resend.
                log(f"WARNING: couldn't mark {user}'s copy as sent: {e}")


def main():
    if not in_active_hours():
        log("outside active hours — nothing to do")
        return
    if not GLYPHIC_API_KEY:
        log("FATAL: GLYPHIC_API_KEY must be set")
        sys.exit(1)

    adc = gcal.google_adc_token()
    users = get_users(adc)
    tokens = TokenCache(adc)
    log(f"notetaker dispatch {'(DRY-RUN)' if DRY_RUN else '(LIVE)'} — "
        f"{len(users)} calendars, polling every {POLL_SECONDS}s for {RUN_SECONDS}s; "
        f"Dobby-hosted meetings without support@: "
        f"{'preview' if DOBBY_HOSTED_DRY_RUN else 'live'}")

    summary = {"would_send": 0, "would_send_dobby_hosted": 0, "sent": 0,
               "already": 0, "errors": 0}
    sent_links = set()
    fail_streak = {}      # user -> consecutive polls their calendar couldn't be read
    deadline = time.time() + RUN_SECONDS
    while True:
        poll(users, tokens, sent_links, summary, fail_streak)
        if time.time() + POLL_SECONDS >= deadline or not in_active_hours():
            break
        time.sleep(POLL_SECONDS)

    log(f"done: {summary}")
    if summary["errors"]:
        slack_notify(
            f":warning: Notetaker Dispatch finished with {summary['errors']} error(s).\n"
            f"{summary}\n```\n" + "\n".join(_log_lines[-15:]) + "\n```"
        )
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FATAL: {e}")
        slack_notify(f":rotating_light: Notetaker Dispatch crashed: {e}\n```\n"
                     + "\n".join(_log_lines[-15:]) + "\n```")
        sys.exit(1)
