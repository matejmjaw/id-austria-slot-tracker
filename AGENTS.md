# Rules for AI agents (all projects)
- Never read, print, copy or ask for secrets: API keys, tokens, passwords, .env files, ~/.ssh, Keychain items.
- Never run: security, with-keychain, printenv, env, or commands that print environment variables.
- If a task needs a secret, stop and tell me which key name is needed. I will run the command myself in a separate tab.
- Never put secrets in code, config files, commits or logs. Use environment variables by name only.
- Never use sudo. Never delete files outside this project. Ask before installing anything.
- Never push directly to main/master or force-push (--force, -f, --force-with-lease). Pushing a feature branch to open a PR for human review is allowed; ask before creating repositories or changing a repository's visibility. Never commit .env or key files.
- Work only inside the current project folder.

## Project Overview
- **Purpose**: Automated Python 3.11 monitor ([tracker.py](tracker.py)) that polls the Austrian BMI appointment portal for open ID Austria registration slots across Vienna police stations (`bundesland: 9`, topic `ID Austria - Registrierung` = `tagId 6`).
- **Behavior**: The portal is a JavaScript SPA (no server-rendered form). `tracker.py` replays the browser bootstrap — `GET Terminvereinbarung?locale=de` for the hidden `applID`, `POST` it back, then keeps the `FNS-CSRF` cookie and sends it as the `FNS-CSRFVALUE` header on every call. It then queries `api/schlagworte/9`, `api/stellen/9/{tagId}` and `POST api/termine` (body: `bundesland`, `stelle`, `tagId`, `anzahl`, `pagination`), filters ISO-8601 `termin` timestamps to the next `MAX_DAYS_AHEAD` days (default `30`), and sends one consolidated alert email via Gmail SMTP (`smtp.gmail.com:465`).
- **Automation**: Hourly trigger (`7 * * * *`) plus an in-run polling loop (every 5 minutes for ~55 minutes) and manual `workflow_dispatch` (with an optional `test_email` input) via GitHub Actions in `.github/workflows/check_slots.yml`. The loop exists because GitHub throttles cron triggers; the trigger only needs to fire once for a full hour of coverage. `.github/workflows/tests.yml` runs the offline unit tests on every pull request (and every push to the default branch).
- **Dependencies** (`requirements.txt`): `requests==2.34.2` (no HTML parser needed — responses are JSON; the polling loop and dedupe use only the standard library).
- **Environment variables** (names only; configured as GitHub Actions secrets in CI):
  - Required for sending alerts: `EMAIL_USER`, `EMAIL_PASS`
  - Optional: `NOTIFICATION_TO` (falls back to `EMAIL_USER`), `MAX_DAYS_AHEAD`, `DISTRICTS`, `POLL_INTERVAL_SECONDS`, `POLL_DURATION_SECONDS`, `BASE_URL`, `REQUEST_TIMEOUT`, `STATE_FILE`, `SEND_TEST_EMAIL`
- **District filter**: `DISTRICTS` accepts district numbers (`20,19`) or Vienna postcodes (`1200,1190`) and is validated against `DISTRICT_STATIONS`, which maps the 14 supported districts to their station name. Districts 2, 4, 6, 7, 9, 13, 14, 17 and 18 have no station for this topic.
- **Alert dedupe**: `STATE_FILE` (default `.cache/seen_slots.json`) holds `station|ISO-timestamp` keys so a persistent slot is mailed once. Keys for a station that failed during a scan are carried forward (not observed ≠ withdrawn) so recovery does not re-alert. In CI the file is restored/saved via `actions/cache`, not committed.
- **Exit codes**: `0` only when the final scan covered every requested station (slots or no slots); `1` when the run ends on an incomplete/failed scan, no scan succeeded at all, or configuration is invalid. A transient blip in an earlier scan is logged but does not redden an otherwise complete run.

## Run / Test / Lint Commands
- **Install dependencies** (Python 3.11):
  `python -m pip install --upgrade pip && pip install -r requirements.txt`
- **Run tracker** (hits live BMI portal and Gmail SMTP when slots are found):
  `python tracker.py` (one scan) or `python tracker.py --loop` (poll until `POLL_DURATION_SECONDS` is up)
- **Send a self-test email** (portal + SMTP round trip, no waiting for a slot):
  `SEND_TEST_EMAIL=1 python tracker.py`
- **Hitting the portal repeatedly during development is discouraged**: pass `DISTRICTS=20,19` to keep a scan to 2 stations instead of 14, and prefer a single run over `--loop`.
- **Offline syntax check**:
  `python -m py_compile tracker.py`
- **Test** (offline, no network or SMTP; stdlib `unittest` only):
  `python -m unittest discover -s tests -v`
- **Lint / Format**: No linter or formatter is configured in this repository.

## Repo-Specific Guardrails
- **Do not run `tracker.py` against live endpoints** during routine development or verification unless explicitly instructed—it makes live HTTP requests to `citizen.bmi.gv.at` and sends real emails via `smtp.gmail.com`.
- **Preserve the API contract**: `tracker.py` depends on the portal's two-step `applID` bootstrap, the `FNS-CSRF` cookie ↔ `FNS-CSRFVALUE` header handshake, the endpoints `api/schlagworte/9`, `api/stellen/9/{tagId}`, `api/termine`, and the JSON shapes (`{"stellen": [...]}` with `id`/`name`, `[{"termin": "<ISO-8601>"}]`). The portal has already been migrated from HTML scraping to this SPA/JSON API once, silently breaking the old selectors (`table-striped`, `timeslotssub`, `chooseTimeslot#`) — verify against the live portal before changing any of this.
- **Keep failures loud**: `401`/`403` raise `PortalSessionError` and abort the scan so the session is rebuilt; a scan where every station fails raises instead of logging "no cancellations"; `fetch_slots` raises on a non-list or non-ascending payload instead of treating it as "no slots"; a requested district with no station in the payload raises instead of shrinking the scan; and `main()` exits `1` when the final scan is incomplete, when no scan succeeded, or when configuration is invalid. Preserve this, or the tracker can go green while scanning nothing.
- **Keep the scan observable**: log per-station outcomes and the earliest available slot. The workflow previously stayed green for weeks while discovering zero stations, so a silent no-op is the failure mode to watch for.
- **Keep CI workflow aligned**: `.github/workflows/check_slots.yml` expects Python 3.11, `requirements.txt`, and `python tracker.py` with the documented secret names (`EMAIL_USER`, `EMAIL_PASS`, `NOTIFICATION_TO`); `.github/workflows/tests.yml` runs the same `python -m unittest discover -s tests -v` on Python 3.11 and 3.12.
- **No real PII or secrets in code**: availability lookups need no personal data, so do not reintroduce form-payload identity fields or commit real personal details or credentials.
