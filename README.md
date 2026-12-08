# Open ID Austria Appointment Tracker

An automated, serverless monitor that checks for open ID Austria registration slots across Vienna police stations and emails an alert the moment a short-notice cancellation appears.

## Why?

As a non-Austrian resident living in Vienna, securing an ID Austria registration appointment through official channels means facing waiting lists that run several months out. This tool automates the process entirely on free cloud infrastructure, scanning every hour and notifying you the moment a slot inside your short-notice window opens up.

## How It Works

- **Direct JSON API polling**: The BMI portal (`citizen.bmi.gv.at`) is a JavaScript single-page app, not a plain HTML form. The tracker performs the same two-step bootstrap a browser does — fetch the entry page, POST the `applID` back, keep the `FNS-CSRF` cookie — and then queries the portal's own JSON API:
  - `GET api/schlagworte/9` — find the `tagId` for "ID Austria - Registrierung"
  - `GET api/stellen/9/{tagId}` — all Vienna police stations offering that topic
  - `POST api/termine` — the next available appointments per station
- **Smart filtering**: Only slots between now and `MAX_DAYS_AHEAD` days out are reported, so the alert actually saves you meaningful waiting time instead of matching the months-out baseline availability.
- **Single consolidated alert**: One email per run, grouped by police station and sorted by date, with the booking link.
- **Loud failures**: If the portal changes, the API errors, or Gmail rejects the mail, the GitHub Actions run fails instead of silently doing nothing.

## Setup Instructions

### 1. Generate a Gmail App Password
Because Google requires 2-Step Verification to use App Passwords, follow these steps:
1. Go to your [Google Account Security Page](https://myaccount.google.com/security).
2. Ensure **2-Step Verification** is turned **On**.
3. In the search bar at the top of the Google Account page, search for **App passwords** and click it.
4. Enter an app name (e.g., `GitHub Tracker`) and click **Create**.
5. Copy the generated **16-character code** (you will use this for your repository secrets).

### 2. Configure Repository Secrets
Add the following secrets under your repository **Settings > Secrets and variables > Actions**:
- `EMAIL_USER`: Your full Gmail address (used to send alerts).
- `EMAIL_PASS`: Your 16-character Gmail App Password.
- `NOTIFICATION_TO`: Your real personal email address where you want to receive slot notifications.

No personal data is sent to the portal — availability lookups only need the Bundesland, the topic, and the station.

### 3. Verify the setup
Go to **Actions > ID Austria Slot Tracker > Run workflow**, tick **Send a test email instead of waiting for a slot**, and run it. You should receive a test email within a minute. The run log also prints the earliest available appointment per station, which is the quickest way to confirm the scraper is still working.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `MAX_DAYS_AHEAD` | `30` | Only alert for slots within this many days |
| `BASE_URL` | BMI portal URL | Override the portal base URL |
| `REQUEST_TIMEOUT` | `25` | Per-request timeout in seconds |

Set `MAX_DAYS_AHEAD` in `.github/workflows/check_slots.yml` to change the alert window without touching code.

## Scheduling caveat

The workflow runs hourly (`7 * * * *`). GitHub does **not** guarantee scheduled execution: runs can be delayed during peak load and queued jobs can be dropped, and top-of-the-hour schedules are the worst affected — which is why the minute offset is `7` and not `0`. If you need dependable sub-hourly polling, trigger the workflow externally via the `workflow_dispatch` REST API or run the script on an always-on machine. GitHub also disables scheduled workflows on public repositories after 60 days without repository activity.

---

*Disclaimer: This is not an official service of the Republic of Austria. All data is automatically retrieved from publicly accessible websites. No guarantee is given for the accuracy, completeness, or timeliness of the displayed appointments. Please verify availability on the respective official website before booking.*
