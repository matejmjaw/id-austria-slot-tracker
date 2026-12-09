# Open ID Austria Appointment Tracker

An automated, serverless monitor that checks for open ID Austria registration slots at Vienna police stations and emails an alert the moment a short-notice cancellation appears.

## Why?

As a non-Austrian resident living in Vienna, securing an ID Austria registration appointment through official channels means facing waiting lists that run several months out. This tool watches for the thing that actually matters — someone cancelling a slot inside your short-notice window — and mails you the moment it happens.

## How It Works

- **Direct JSON API polling**: The BMI portal (`citizen.bmi.gv.at`) is a JavaScript single-page app, not a plain HTML form. The tracker performs the same two-step bootstrap a browser does — fetch the entry page, POST the `applID` back, keep the `FNS-CSRF` cookie — and then queries the portal's own JSON API:
  - `GET api/schlagworte/9` — find the `tagId` for "ID Austria - Registrierung"
  - `GET api/stellen/9/{tagId}` — all Vienna police stations offering that topic
  - `POST api/termine` — the next available appointments per station
- **District filter**: Only the districts you care about are scanned, which keeps the load on a public portal low and the run fast.
- **Short-notice window**: Only slots between now and `MAX_DAYS_AHEAD` days out are reported, so the alert saves you real waiting time instead of matching the months-out baseline availability.
- **Deduped alerts**: A small state file (restored through the Actions cache) means you get one email when a slot appears, not one per scan. If a slot disappears and is released again, you are told again. If a station fails to answer during a scan, its previously reported slots stay in the state file, so a recovery does not re-alert the same appointments.
- **Resilient cadence**: GitHub throttles `schedule` triggers badly, so each run polls every 5 minutes for ~55 minutes internally (11 checks). Even a single trigger per day still means 11 checks.
- **Loud failures**: If the portal changes, the API errors, or Gmail rejects the mail, the run fails instead of silently doing nothing. A run is only green when its **final** scan covered every requested station; an earlier blip is logged but does not redden an otherwise complete run.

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

### 3. Choose your districts
Edit `DISTRICTS` in `.github/workflows/check_slots.yml`. The value accepts **district numbers** or **Vienna postcodes**, comma separated:

```yaml
DISTRICTS: '20,19,11,12,10'   # or: '1200,1190,1110,1120,1100'
```

Leave it empty to scan all 14 stations. Picking your 5 roughly halves the requests sent to the portal and makes each scan faster.

### 4. Verify the setup
Go to **Actions > ID Austria Slot Tracker > Run workflow**, tick **Send a test email instead of waiting for a slot**, and run it. You should receive a test email within a minute. The run log prints every station's earliest slot, which is the quickest way to confirm the scraper is still working.

## Districts and stations

Only these Vienna districts have a police station offering ID Austria registration. A district that is not listed (2, 4, 6, 7, 9, 13, 14, 17, 18) has no station for this topic — pick the nearest listed one instead.

| District | Postcode | Police station |
| --- | --- | --- |
| 1 | 1010 | Innere Stadt |
| 3 | 1030 | Landstraße |
| 5 | 1050 | Margareten |
| 8 | 1080 | Josefstadt |
| 10 | 1100 | Favoriten |
| 11 | 1110 | Simmering |
| 12 | 1120 | Meidling |
| 15 | 1150 | Fünfhaus |
| 16 | 1160 | Ottakring |
| 19 | 1190 | Döbling |
| 20 | 1200 | Brigittenau |
| 21 | 1210 | Floridsdorf |
| 22 | 1220 | Donaustadt |
| 23 | 1230 | Liesing |

An unknown district or postcode fails the run with a list of supported values, rather than silently scanning nothing.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `DISTRICTS` | *(empty — all 14)* | Districts or postcodes to scan |
| `MAX_DAYS_AHEAD` | `30` | Only alert for slots within this many days. Kept deliberately short: longer windows mostly match the months-out baseline instead of a useful cancellation. |
| `POLL_INTERVAL_SECONDS` | `300` | Delay between scans inside one run |
| `POLL_DURATION_SECONDS` | `3300` | How long a single run keeps scanning |
| `SEND_TEST_EMAIL` | *(unset)* | `1` sends a test mail and exits |
| `BASE_URL` | BMI portal URL | Override the portal base URL |
| `REQUEST_TIMEOUT` | `25` | Per-request timeout in seconds |
| `STATE_FILE` | `.cache/seen_slots.json` | Dedupe state location |

## Exit codes

- `0` — the final scan covered every requested station, whether or not slots were found.
- `1` — the run ended on an incomplete or failed scan, no scan succeeded at all, or configuration (for example an unknown district) is invalid.

An incomplete scan means at least one requested station did not answer, or a requested district has no station in the portal payload. The tracker refuses to silently scan a smaller set than you asked for.

## Running locally

```bash
pip install -r requirements.txt

DISTRICTS=20,19 python tracker.py          # one scan
DISTRICTS=20,19 python tracker.py --loop   # poll until POLL_DURATION_SECONDS is up
```

Local runs never touch your machine in the background — `tracker.py` only runs when you invoke it.

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite is fully offline — no portal requests, no SMTP — and runs in CI before every scan, plus on every pull request and every push to the default branch via `.github/workflows/tests.yml` (Python 3.11 and 3.12). It covers district/postcode parsing, slot parsing and ordering, payload-shape drift, the dedupe state machine, session-expiry handling, SMTP failures, and the exit-code rules.

## Scheduling caveat

GitHub does **not** guarantee scheduled execution. Runs can be delayed during peak load, queued jobs can be dropped, and top-of-the-hour schedules are the worst affected — hence the `7` minute offset and the in-run polling loop. GitHub also disables scheduled workflows on public repositories after 60 days without repository activity, so a commit now and then keeps the tracker alive.

Running a ~55 minute job every hour is only free because this repository is public. If you ever make it private, the Actions minutes would be billed.

---

*Disclaimer: This is not an official service of the Republic of Austria. All data is automatically retrieved from publicly accessible websites. No guarantee is given for the accuracy, completeness, or timeliness of the displayed appointments. Please verify availability on the respective official website before booking.*
