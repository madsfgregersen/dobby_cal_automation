#!/usr/bin/env python3
"""
Meeting Sync — Step 1 of Dobby's automated meeting management.

Reads every team member's Google Calendar a week ahead and creates/updates a
matching record in the Notion "Meeting Notes DB", stamped with the Google
Calendar event ID as the join key. Attendees are resolved from participant
emails to Notion workspace users. Human prep (the page body, Area, Category,
Project) is never altered.

Auth is keyless: Workload Identity Federation gets us the service account,
domain-wide delegation lets that account read each user's calendar. No key files.

Runs hourly in GitHub Actions. Safe to run repeatedly — it's idempotent on the
Calendar Event ID.
"""

import json
import os
import sys
import time
import datetime as dt
import re
import urllib.parse

import requests
import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest

import directory_users
from logsafe import redact   # public repo: keep logs free of personal data

# ----------------------------------------------------------------- CONFIG ---

SERVICE_ACCOUNT_EMAIL = "meeting-sync@dobby-workspace-automations.iam.gserviceaccount.com"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"

MEETINGS_DB_ID = "280db974-b757-8050-b523-c091e4c3ffd3"    # Meeting Notes DB
CUSTOMERS_DB_ID = "280db974-b757-80f3-a1a0-db38f8c584d4"   # Customer Database

# Attendees on these domains do NOT count as "external". An event with only
# internal attendees (standups, 1:1s) is skipped.
INTERNAL_DOMAINS = {"dobby.io"}

WINDOW_DAYS = 7          # how far ahead to sync
NOTION_VERSION = "2022-06-28"

# Team calendars to read. Managed via the CALENDAR_USERS GitHub Actions
# *variable* (comma-separated emails) so the list can change without a code
# edit. The list below is only a fallback.
DEFAULT_CALENDAR_USERS = [
    "mg@dobby.io",
    "dm@dobby.io",
]

# Exact Notion property names (must match the DB precisely).
P_TITLE = "Meeting name"
P_DATE = "Date & Time"
P_PARTICIPANTS = "Participants"
P_ATTENDEES = "Attendees"
P_EVENT_ID = "Calendar Event ID"
P_STATUS = "Status"
P_CUSTOMER = "Customer"
P_AREA = "Area"
P_CATEGORY = "Category"
P_CUST_NAME = "Name"
P_CUST_EMAIL = "Email"

# Applied to a meeting when it matches a customer (and no title rule below fires).
CUSTOMER_AREA = "Customer Success"       # exact option name in the Area select
CUSTOMER_CATEGORY = ["Customer call"]    # exact option name in the Category multi-select

# Title-based labelling — how INTERNAL meetings (and any others) get an Area and
# Category even when they don't match a customer. Each rule is
#   (substring, Area, [Category, ...])
# The substring is matched case-insensitively anywhere in the meeting title and
# the FIRST matching rule wins. Names must exactly match existing Notion options
# (Area select; Category multi-select options include: Standup, Customer call,
# Planning, Training, Technical, Presentation, Other). Edit this table freely —
# no other code change is needed. A meeting that matches NO rule but DOES match a
# customer falls back to CUSTOMER_AREA / CUSTOMER_CATEGORY above.
TITLE_LABEL_RULES = [
    ("cs team weekly", "Customer Success", ["Standup"]),
    ("cs weekly",      "Customer Success", ["Standup"]),   # e.g. "CS weekly planning and prioritisation"
    # Add more here, e.g.:
    # ("cph team weekly", "<Area option>", ["Standup"]),
    # ("sales / marketing sync", "<Area option>", ["Standup"]),
]

# A meeting with fewer than this many participants is skipped.
MIN_PARTICIPANTS = 2

NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")

# Preview mode — logs would-be Notion writes without making them. Only an
# explicit true/1/yes enables it, so a missing or empty env keeps writes ON and
# can't accidentally silence the live sync. Use it to preview before turning on
# company-wide discovery.
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("true", "1", "yes")

# Google's sign-in endpoint and Notion occasionally return a 5xx or time out for
# a single request. Those are retried (RETRY_DELAYS); if one still fails it is
# logged as a WARNING and picked up by the next run 15 min later. The run only
# fails on a real error (e.g. a 4xx such as lost access) or when more than
# TRANSIENT_TOLERANCE items hit glitches in one run (looks like an outage).
RETRY_DELAYS = (2, 5)        # seconds between the 3 attempts
TRANSIENT_TOLERANCE = 2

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
    except Exception as e:  # never let notification failure mask the real error
        print(f"slack notify failed: {e}", flush=True)


# ---------------------------------------------------- GOOGLE AUTH (KEYLESS) --

def google_adc_token():
    """Access token for the service account itself, via WIF/ADC."""
    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(GoogleAuthRequest())
    return creds.token


def delegated_user_token(adc_token, user_email):
    """
    Mint an access token that acts *as user_email* (domain-wide delegation),
    without a key file:
      1. build a JWT claim set impersonating the user,
      2. have the service account sign it (IAM Credentials signJwt),
      3. exchange the signed JWT for a user-scoped access token.
    """
    now = int(time.time())
    claims = {
        "iss": SERVICE_ACCOUNT_EMAIL,
        "sub": user_email,
        "scope": CALENDAR_SCOPE,
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }
    sign_url = (
        "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
        f"{SERVICE_ACCOUNT_EMAIL}:signJwt"
    )
    r = requests.post(
        sign_url,
        headers={"Authorization": f"Bearer {adc_token}"},
        json={"payload": json.dumps(claims)},
        timeout=30,
    )
    r.raise_for_status()
    signed_jwt = r.json()["signedJwt"]

    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": signed_jwt,
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


# --------------------------------------------------------------- CALENDAR ----

def window_bounds():
    now = dt.datetime.now(dt.timezone.utc)
    return now.isoformat(), (now + dt.timedelta(days=WINDOW_DAYS)).isoformat()


def list_events(user_email, user_token, time_min, time_max):
    base = (
        "https://www.googleapis.com/calendar/v3/calendars/"
        f"{urllib.parse.quote(user_email)}/events"
    )
    params = {
        "timeMin": time_min,
        "timeMax": time_max,
        "singleEvents": "true",      # expand recurring into per-occurrence events
        "orderBy": "startTime",
        "maxResults": 250,
        "showDeleted": "true",       # so cancelled occurrences can be marked
    }
    events = []
    page_token = None
    while True:
        if page_token:
            params["pageToken"] = page_token
        r = requests.get(
            base,
            headers={"Authorization": f"Bearer {user_token}"},
            params=params,
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        events.extend(data.get("items", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return events


# ------------------------------------------------------------------ NOTION ---

def notion_request(method, url, idempotent=True, **kwargs):
    """Notion call with basic retry on rate-limit / transient errors.
    Timeouts are retried only for idempotent calls: a timed-out page CREATE may
    have gone through, and retrying it could create a duplicate page."""
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    for attempt in range(5):
        try:
            r = requests.request(method, url, headers=headers, timeout=30, **kwargs)
        except (requests.Timeout, requests.ConnectionError):
            if not idempotent or attempt >= len(RETRY_DELAYS):
                raise
            time.sleep(RETRY_DELAYS[attempt])
            continue
        if r.status_code == 429 or r.status_code >= 500:
            wait = float(r.headers.get("Retry-After", 1 + attempt))
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def parse_domains(text):
    """'@equiserve.co.za; @branduka.co.za' -> {'equiserve.co.za','branduka.co.za'}"""
    out = set()
    for part in re.split(r"[;,\s]+", text or ""):
        d = part.strip().lstrip("@").lower()
        if d and "." in d:
            out.add(d)
    return out


def load_customer_domain_map():
    """Build {domain: {'id': page_id, 'name': customer}} from the Customer DB."""
    domain_map = {}
    url = f"https://api.notion.com/v1/databases/{CUSTOMERS_DB_ID}/query"
    payload = {"page_size": 100}
    while True:
        data = notion_request("POST", url, data=json.dumps(payload))
        for page in data.get("results", []):
            props = page.get("properties", {})
            name = "".join(
                t.get("plain_text", "")
                for t in props.get(P_CUST_NAME, {}).get("title", [])
            )
            email_text = "".join(
                t.get("plain_text", "")
                for t in props.get(P_CUST_EMAIL, {}).get("rich_text", [])
            )
            for domain in parse_domains(email_text):
                # first writer wins; warn on genuine collisions between customers
                if domain in domain_map and domain_map[domain]["id"] != page["id"]:
                    log(f"WARNING: one e-mail domain maps to two customers "
                        f"(pages {domain_map[domain]['id']} & {page['id']}); keeping the first")
                    continue
                domain_map[domain] = {"id": page["id"], "name": name}
        if not data.get("has_more"):
            break
        payload["start_cursor"] = data["next_cursor"]
    log(f"loaded {len(domain_map)} customer domains")
    return domain_map


def load_notion_user_map():
    """Build {email: user_id} for Notion workspace members. Requires the
    integration's 'read user information including email addresses' capability;
    without it emails come back absent and the map is simply empty (no match)."""
    users = {}
    url = "https://api.notion.com/v1/users"
    start_cursor = None
    while True:
        params = {"page_size": 100}
        if start_cursor:
            params["start_cursor"] = start_cursor
        data = notion_request("GET", url, params=params)
        for u in data.get("results", []):
            if u.get("type") == "person":
                email = (u.get("person") or {}).get("email")
                if email:
                    users[email.lower()] = u["id"]
        if not data.get("has_more"):
            break
        start_cursor = data.get("next_cursor")
    log(f"loaded {len(users)} Notion users with emails")
    return users


def resolve_attendees(emails, user_map):
    """Map participant emails to Notion user references (internal folks only —
    external customers aren't workspace users, so they simply don't match)."""
    people, seen = [], set()
    for e in emails:
        uid = user_map.get(e.lower())
        if uid and uid not in seen:
            seen.add(uid)
            people.append({"id": uid})
    return people


def find_meeting_by_event_id(event_id):
    url = f"https://api.notion.com/v1/databases/{MEETINGS_DB_ID}/query"
    payload = {
        "filter": {"property": P_EVENT_ID, "rich_text": {"equals": event_id}},
        "page_size": 1,
    }
    data = notion_request("POST", url, data=json.dumps(payload))
    results = data.get("results", [])
    return results[0] if results else None


def _rich_text(value):
    return [{"type": "text", "text": {"content": value[:2000]}}] if value else []


def labels_for(title, customer_id):
    """Decide (Area, [Category]) for a meeting. A title rule wins — so internal
    meetings (standups, planning, ...) get labelled even without a customer —
    otherwise a customer-matched meeting falls back to the customer defaults;
    otherwise no labels. Returns (area_or_None, category_list_or_None)."""
    t = (title or "").lower()
    for needle, area, category in TITLE_LABEL_RULES:
        if needle in t:
            return area, list(category)
    if customer_id:
        return CUSTOMER_AREA, list(CUSTOMER_CATEGORY)
    return None, None


def create_meeting(event_id, title, start, end, emails, customer_id, area, category, user_map):
    if DRY_RUN:
        log(f"[DRY-RUN] would create event {event_id} @ {start}")
        return
    props = {
        P_TITLE: {"title": [{"type": "text", "text": {"content": title[:2000]}}]},
        P_DATE: {"date": {"start": start, "end": end}},
        P_PARTICIPANTS: {"rich_text": _rich_text("; ".join(sorted(emails)))},
        P_EVENT_ID: {"rich_text": _rich_text(event_id)},
        P_STATUS: {"select": {"name": "Planned"}},
    }
    people = resolve_attendees(emails, user_map)
    if people:
        props[P_ATTENDEES] = {"people": people}
    if customer_id:
        props[P_CUSTOMER] = {"relation": [{"id": customer_id}]}
    if area:
        props[P_AREA] = {"select": {"name": area}}
    if category:
        props[P_CATEGORY] = {"multi_select": [{"name": c} for c in category]}
    notion_request(
        "POST",
        "https://api.notion.com/v1/pages",
        idempotent=False,
        data=json.dumps({"parent": {"database_id": MEETINGS_DB_ID}, "properties": props}),
    )


def update_meeting(page, title, start, end, emails, customer_id, area, category, user_map):
    """Update machine-owned fields only. Never touch Status. Fill
    Customer/Area/Category/Attendees only when currently empty (protects edits).
    Because it's fill-if-empty, an existing record that's missing Area/Category
    gets labelled on the next sync once a rule (or customer match) applies."""
    if DRY_RUN:
        log(f"[DRY-RUN] would update page {page['id']} @ {start}")
        return
    props = {
        P_TITLE: {"title": [{"type": "text", "text": {"content": title[:2000]}}]},
        P_DATE: {"date": {"start": start, "end": end}},
        P_PARTICIPANTS: {"rich_text": _rich_text("; ".join(sorted(emails)))},
    }
    ex = page.get("properties", {})
    if not ex.get(P_ATTENDEES, {}).get("people", []):
        people = resolve_attendees(emails, user_map)
        if people:
            props[P_ATTENDEES] = {"people": people}
    if customer_id and not ex.get(P_CUSTOMER, {}).get("relation", []):
        props[P_CUSTOMER] = {"relation": [{"id": customer_id}]}
    if area and not ex.get(P_AREA, {}).get("select"):
        props[P_AREA] = {"select": {"name": area}}
    if category and not ex.get(P_CATEGORY, {}).get("multi_select", []):
        props[P_CATEGORY] = {"multi_select": [{"name": c} for c in category]}
    notion_request(
        "PATCH",
        f"https://api.notion.com/v1/pages/{page['id']}",
        data=json.dumps({"properties": props}),
    )


def mark_cancelled(page):
    if DRY_RUN:
        log(f"[DRY-RUN] would mark cancelled (page {page['id']})")
        return
    notion_request(
        "PATCH",
        f"https://api.notion.com/v1/pages/{page['id']}",
        data=json.dumps({"properties": {P_STATUS: {"select": {"name": "Cancelled"}}}}),
    )


# --------------------------------------------------------------- CORE LOOP ---

def handle_event(ev, domain_map, user_map, summary):
    event_id = ev.get("id")
    if not event_id:
        summary["skipped"] += 1
        return

    # Respect events the organizer marked Private/Confidential — don't surface
    # them in the shared Notion DB.
    if ev.get("visibility") in ("private", "confidential"):
        summary["skipped"] += 1
        return

    existing = find_meeting_by_event_id(event_id)

    # Cancellations: mark, never delete. Skip if we never had a record.
    if ev.get("status") == "cancelled":
        if existing:
            mark_cancelled(existing)
            summary["cancelled"] += 1
        else:
            summary["skipped"] += 1
        return

    attendees = [a for a in ev.get("attendees", []) if not a.get("resource")]
    emails = [a["email"] for a in attendees if a.get("email")]

    if len(emails) < MIN_PARTICIPANTS:
        summary["skipped"] += 1  # solo blocks / 1-person holds
        return

    domains = {e.split("@")[-1].lower() for e in emails if "@" in e}
    external = domains - INTERNAL_DOMAINS

    # All meetings are processed, internal ones included. External domains are
    # only used to match a customer; an internal-only meeting simply gets no
    # customer and a blank Customer field.
    matched = {domain_map[d]["id"] for d in external if d in domain_map}
    customer_id = next(iter(matched)) if len(matched) == 1 else None
    if len(matched) > 1:
        log(f"event {event_id}: matched multiple customers, leaving Customer blank")

    title = ev.get("summary") or "(no title)"
    start = ev["start"].get("dateTime") or ev["start"].get("date")
    end = ev["end"].get("dateTime") or ev["end"].get("date")
    area, category = labels_for(title, customer_id)

    if existing:
        update_meeting(existing, title, start, end, emails, customer_id, area, category, user_map)
        summary["updated"] += 1
    else:
        create_meeting(event_id, title, start, end, emails, customer_id, area, category, user_map)
        summary["created"] += 1


def get_calendar_users(adc_token):
    """USER_SOURCE=directory discovers all active users live (whole company);
    otherwise use the manual CALENDAR_USERS list. If discovery fails (e.g. the
    Directory scope hasn't propagated), fall back to the manual list with a
    warning rather than taking the whole run down."""
    manual = [u.strip() for u in os.environ.get("CALENDAR_USERS", "").split(",") if u.strip()]
    manual = manual or DEFAULT_CALENDAR_USERS
    if os.environ.get("USER_SOURCE", "list").strip().lower() == "directory":
        try:
            users = directory_users.list_active_users(adc_token)
            log(f"discovered {len(users)} active users via Directory API")
            return users
        except Exception as e:
            log(f"WARNING: Directory discovery failed ({e}); "
                f"falling back to manual list of {len(manual)} users")
            return manual
    return manual


def _transient(exc):
    """Timeouts, dropped connections and 5xx/429 responses: worth retrying, and
    harmless to leave for the next run. A 4xx (e.g. a missing delegation scope
    or a Notion permission problem) is a real error."""
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    resp = getattr(exc, "response", None)
    return resp is not None and (resp.status_code == 429 or resp.status_code >= 500)


def with_retry(fn, *args):
    for delay in RETRY_DELAYS + (None,):
        try:
            return fn(*args)
        except Exception as e:
            if delay is None or not _transient(e):
                raise
            time.sleep(delay)


def record_failure(what, e, summary):
    if _transient(e):
        log(f"WARNING: {what} (temporary error, next run will retry): {e}")
        summary["transient"] += 1
    else:
        log(f"ERROR {what}: {e}")
        summary["errors"] += 1


def main():
    if not NOTION_TOKEN:
        log("FATAL: NOTION_TOKEN is not set")
        sys.exit(1)

    summary = {"created": 0, "updated": 0, "cancelled": 0, "skipped": 0,
               "transient": 0, "errors": 0}

    adc = google_adc_token()
    domain_map = load_customer_domain_map()
    user_map = load_notion_user_map()
    users = get_calendar_users(adc)
    time_min, time_max = window_bounds()
    log(f"syncing {len(users)} calendars{' (DRY-RUN)' if DRY_RUN else ''}, "
        f"window {time_min} .. {time_max}")

    # Collect across all users, deduped by event id (invited events share an id
    # across attendees' calendars, so this avoids redundant writes).
    events_by_id = {}
    for user in users:
        try:
            token = with_retry(delegated_user_token, adc, user)
            for ev in with_retry(list_events, user, token, time_min, time_max):
                eid = ev.get("id")
                if not eid:
                    continue
                # Prefer a copy that actually carries attendees.
                if eid not in events_by_id or (
                    ev.get("attendees") and not events_by_id[eid].get("attendees")
                ):
                    events_by_id[eid] = ev
        except Exception as e:
            record_failure(f"reading calendar for {user}", e, summary)

    for ev in events_by_id.values():
        try:
            handle_event(ev, domain_map, user_map, summary)
        except Exception as e:
            record_failure(f"on event {ev.get('id')}", e, summary)

    if summary["transient"] > TRANSIENT_TOLERANCE:
        log(f"ERROR: {summary['transient']} temporary errors in one run "
            f"(more than {TRANSIENT_TOLERANCE}) — Google or Notion may be down")
        summary["errors"] += 1

    log(f"done: {summary}")

    if summary["errors"]:
        slack_notify(
            f":warning: Meeting Sync finished with {summary['errors']} error(s).\n"
            f"{summary}\n```\n" + "\n".join(_log_lines[-15:]) + "\n```"
        )
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FATAL: {e}")
        slack_notify(
            f":rotating_light: Meeting Sync crashed: {e}\n```\n"
            + "\n".join(_log_lines[-15:]) + "\n```"
        )
        sys.exit(1)
