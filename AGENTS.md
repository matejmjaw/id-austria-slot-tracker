# Rules for AI agents (all projects)
- Never read, print, copy or ask for secrets: API keys, tokens, passwords, .env files, ~/.ssh, Keychain items.
- Never run: security, with-keychain, printenv, env, or commands that print environment variables.
- If a task needs a secret, stop and tell me which key name is needed. I will run the command myself in a separate tab.
- Never put secrets in code, config files, commits or logs. Use environment variables by name only.
- Never use sudo. Never delete files outside this project. Ask before installing anything.
- Never push directly to main/master or force-push (--force, -f, --force-with-lease). Pushing a feature branch to open a PR for human review is allowed; ask before creating repositories or changing a repository's visibility. Never commit .env or key files.
- Work only inside the current project folder.

## Project Overview
- **Purpose**: Automated Python 3.11 monitor ([tracker.py](tracker.py)) that polls the Austrian BMI appointment portal for open ID Austria registration slots across Vienna police stations (`bundesland: "9"`).
- **Behavior**: Fetches hidden form inputs and station options (`select` with `"stelle"` in `id`), submits a POST per station, parses `table.table-striped` rows (`timeslotssub` / `chooseTimeslot#`) for `DD.MM.YYYY` dates within `MAX_DAYS_AHEAD` (default `30` days), and sends an alert email via Gmail SMTP (`smtp.gmail.com:465`) when slots are found.
- **Automation**: Runs every 10 minutes (and on manual `workflow_dispatch`) via GitHub Actions in `.github/workflows/check_slots.yml`.
- **Dependencies** (`requirements.txt`): `requests==2.31.0`, `beautifulsoup4==4.12.3`.
- **Environment variables** (names only; configured as GitHub Actions secrets in CI):
  - Required for sending alerts: `EMAIL_USER`, `EMAIL_PASS`
  - Optional: `NOTIFICATION_TO` (defaults to `EMAIL_USER`), `TARGET_URL`, `USER_LASTNAME`, `USER_FIRSTNAME`, `USER_DOB`, `USER_EMAIL`, `MAX_DAYS_AHEAD`

## Run / Test / Lint Commands
- **Install dependencies** (Python 3.11):
  `python -m pip install --upgrade pip && pip install -r requirements.txt`
- **Run tracker** (hits live BMI portal and Gmail SMTP when slots are found):
  `python tracker.py`
- **Offline syntax check**:
  `python -m py_compile tracker.py`
- **Test**: No automated test suite is configured in this repository.
- **Lint / Format**: No linter or formatter is configured in this repository.

## Repo-Specific Guardrails
- **Do not run `tracker.py` against live endpoints** during routine development or verification unless explicitly instructed—it makes live HTTP requests to `citizen.bmi.gv.at` and sends real emails via `smtp.gmail.com`.
- **Preserve scraping & form contracts**: `tracker.py` depends on specific BMI portal form fields (`bundesland`, `schlagwort`, `stelle`, `anzahl`, `familienname`, `vorname`, `geburtsdatum`, `email`), hidden inputs, and HTML selectors (`stelle`, `table-striped`, `timeslotssub`, `chooseTimeslot#`). Do not alter them without verifying against actual portal markup.
- **Keep CI workflow aligned**: `.github/workflows/check_slots.yml` expects Python 3.11, `requirements.txt`, and `python tracker.py` with the documented secret names.
- **No real PII or secrets in code**: Keep `USER_*` defaults as dummy placeholders and never commit real personal details or credentials.
