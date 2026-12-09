# Dobby meeting automation

Carries every Dobby meeting from Google Calendar to a recorded, summarised
record in Notion, with no manual copying:

1. **Prepare** — `sync.py` creates a record in the Notion **Meeting Notes DB**
   for every meeting with 2+ people in the next 7 days, linked to the customer.
2. **Get the recorder in** — `attendee_sync.py` adds the recording account
   `support@dobby.io` to meetings Dobby hosts, so Airspeed's notetaker joins
   automatically. `notetaker_dispatch.py` sends the notetaker directly to
   meetings support@ isn't invited to (customer-hosted and last-minute ones).
3. **Follow up** — `airspeed_sync.py` picks up each finished Airspeed
   recording, has Claude write a summary (prompts in `prompts.py`), files it on
   the matching Notion record with the recording link and marks it Completed.

Everything runs in GitHub Actions. Google access is keyless (Workload Identity
Federation); the other keys are GitHub secrets. Never commit a key, a meeting
link, an e-mail address, a meeting title or a customer name, and never log
one: this repository is public, and so are its run logs. Every log line passes
through `logsafe.redact()`, which catches links and e-mail addresses but not
titles or names.

## Files

| File | Workflow | What it does |
| --- | --- | --- |
| `sync.py` | `meeting-sync.yml` | Calendar → Notion prep records |
| `attendee_sync.py` | `attendee-sync.yml` | Adds support@ to Dobby-hosted meetings, silently |
| `notetaker_dispatch.py` | `airspeed-sync.yml` (job `notetaker`) | Sends the Airspeed notetaker when support@ is missing |
| `airspeed_sync.py`, `prompts.py` | `airspeed-sync.yml` (job `sync`) | Airspeed recording → Claude summary → Notion |
| `directory_users.py` | (shared) | Lists all active Google Workspace users |
| `logsafe.py` | (shared) | Strips links and e-mail addresses from every log line |

## Schedules

All times Copenhagen. GitHub's own timer is unreliable (runs often land hours
apart), so the time-critical workflows are started by Google Cloud Scheduler
(project `dobby-workspace-automations`), which calls GitHub's "run workflow" API
with a fine-grained token (Actions: write on this repo only).

| Workflow | Started by | Cadence |
| --- | --- | --- |
| Meeting Sync | Cloud Scheduler `meeting-sync-trigger` + hourly GitHub timer as backstop | Every 15 min, Mon–Fri 07:00–18:45; hourly otherwise. Runs never overlap. |
| Airspeed Sync | Cloud Scheduler `airspeed-sync-trigger` | Every 30 min. The `sync` job polls every 90 s for ~26 min; the `notetaker` job checks every 60 s for ~28 min (06:00–22:00). |
| Attendee Sync | GitHub timer only | Nominally every 15 min 06:00–20:00; in practice 2–3 runs a day. |

Any workflow can be started by hand: Actions → the workflow → **Run workflow**.

## Services and access

| Service | Used for | Access |
| --- | --- | --- |
| Google Workspace | Read calendars, add support@, private "notetaker sent" markers, list users | Service account `meeting-sync@dobby-workspace-automations.iam.gserviceaccount.com`, reached keylessly via Workload Identity Federation (pool `github-pool`, provider `github-provider`), acting as each user through domain-wide delegation |
| Notion | Meeting Notes DB, Customer Database | Internal integration "meeting-sync"; both databases shared with it; needs "read user information including email addresses" |
| Airspeed (Glyphic) | Recordings, transcripts, sending the notetaker | REST API `api.glyphic.ai/v1`, API key |
| Anthropic | Summaries | `claude-haiku-4-5`, about 2 US cents a meeting |

Google access needs two grants to stay in place:

- The service account holds **Service Account Token Creator** on itself
  (needed to sign the delegation JWT):

  ```
  gcloud iam service-accounts add-iam-policy-binding \
    meeting-sync@dobby-workspace-automations.iam.gserviceaccount.com \
    --member="serviceAccount:meeting-sync@dobby-workspace-automations.iam.gserviceaccount.com" \
    --role="roles/iam.serviceAccountTokenCreator"
  ```

- Its domain-wide delegation entry (Workspace Admin → Security → API controls)
  lists **all three** scopes. Editing the entry replaces the whole list, so
  always re-enter all three:

  ```
  https://www.googleapis.com/auth/calendar.readonly
  https://www.googleapis.com/auth/calendar.events
  https://www.googleapis.com/auth/admin.directory.user.readonly
  ```

## Configuration

Repo → Settings → Secrets and variables → Actions. Changes apply from the next
run; no code change needed.

**Secrets**

| Secret | Used by |
| --- | --- |
| `NOTION_TOKEN` | Meeting sync, summary sync |
| `GLYPHIC_API_KEY` | Summary sync, notetaker dispatch |
| `ANTHROPIC_API_KEY` | Summary sync |
| `SLACK_WEBHOOK_URL` | Optional: posts failures to Slack. Not set today, so failures arrive only as GitHub e-mails. |

**Variables**

| Variable | Effect |
| --- | --- |
| `USER_SOURCE` | `directory` = cover every active Workspace user. Anything else uses the lists below. |
| `CALENDAR_USERS` | Fallback list of calendars if the directory can't be read |
| `ATTENDEE_SYNC_USERS` | Manual list for the attendee sync (ignored with `directory`) |
| `USER_EXCLUDE` | Optional: comma-separated e-mails to leave out |
| `DIRECTORY_ADMIN` | Optional: admin to act as when listing users (default mg@dobby.io) |
| `NOTETAKER_USERS` | Optional: limit the notetaker dispatch to some users |
| `MEETING_SYNC_DRY_RUN` | `true` = log only, write nothing |
| `ATTENDEE_SYNC_DRY_RUN` | Same, for the attendee sync |
| `NOTETAKER_DRY_RUN` | Same, for the notetaker dispatch |
| `NOTETAKER_DOBBY_HOSTED_DRY_RUN` | `false` = also send the notetaker to Dobby-hosted meetings that start without support@ |

All dry-run switches are `false` (live). To pause one automation, set its
dry-run variable to `true`. To stop a workflow completely, disable it in the
Actions tab and pause its Cloud Scheduler job.

## Rules worth knowing

**Meeting sync**
- Every meeting with 2+ participants, internal ones included. Solo blocks and
  Private/Confidential events are skipped. Window: 7 days ahead.
- Keyed on the Calendar Event ID, so it updates rather than duplicates.
  Cancellations are marked `Cancelled`, never deleted.
- Customer = match of attendee e-mail domains against the Customer Database's
  Email field. A match sets Area = Customer Success, Category = Customer call.
  `TITLE_LABEL_RULES` in `sync.py` labels recurring internal meetings.

**What it writes in Notion**

| Field | Rule |
| --- | --- |
| Meeting name, Date & Time, Participants | Overwritten every run |
| Calendar Event ID | Set once; the join key |
| Status | Planned on creation, Cancelled on cancellation, Completed when a summary lands; otherwise untouched |
| Customer, Area, Category, Attendees | Filled only while empty, so manual corrections stick |
| Summary, Recording URL, Airspeed Call ID | Written by the summary sync; the Call ID stops double-processing |
| Page body | Never touched, except the summary sync appends a recording link and a Summary section |

**Notetaker dispatch**
- Sends the notetaker when a meeting has a Teams/Zoom/Meet link, lacks
  support@, is accepted or tentative by a Dobby attendee, has 2+ people, isn't
  Private and isn't tagged `[no-notetaker]` in the title or description.
- Window: 2 min before to 10 min after the start. One notetaker per link and
  start time; a moved meeting gets a new one.

**Summary sync**
- Looks back 3 days; skips calls under 3 minutes.
- Prompt by meeting type: internal (only dobby.io), customer_success (known
  customer domain), sales (other external).
- Matches a call to a record by start time (±90 min) plus shared participants
  or customer domain; internal-only calls also need a shared title word. A
  record already holding another call, or Cancelled, is never used. No safe
  match → a new record rather than a guess.
- To redo a summary, clear the record's Airspeed Call ID in Notion.

**Resilience**
- One-off Google/Notion errors are retried and don't fail the run; a run fails
  on a real error or on more than 2 temporary errors.
- The `sync` job stops before the next trigger so runs aren't cancelled.

## Monitoring

A GitHub "run failed" e-mail is the signal to look. In the run log, each job
ends with a `done:` line counting what it did; `ERROR` lines explain a failure,
`WARNING` lines are retried or deferred problems.

## Known limitations

- Records appear only 7 days ahead (by choice).
- The attendee sync depends on GitHub's unreliable timer; the notetaker
  dispatch covers meetings that start without support@.
- Meetings hosted or accepted by colleagues with their own calendar connected in
  Airspeed can get two notetakers. A rule to hold support's back was tried and
  rolled back (6e26df4).
- A hard-deleted (not cancelled) event can stay Planned in Notion.
- Teams lobbies need someone to admit "Dobby Notetaker".
- Airspeed has no webhooks, so summaries arrive by polling.

## Changing the code

Edit, commit and push to `main`; the next run uses it. Test risky changes with
the matching dry-run variable set to `true` first. Python 3.12; dependencies in
`requirements.txt`.
