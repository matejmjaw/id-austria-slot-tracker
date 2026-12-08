#!/usr/bin/env python3
"""Monitor the Austrian BMI appointment portal for short-notice ID Austria slots.

The portal (ETV / "SVA" Terminvereinbarung) was migrated to a JavaScript single
page application. There is no server-rendered HTML form any more, so this script
talks to the JSON API the page itself uses:

    GET  Terminvereinbarung?locale=de          -> bootstrap page containing applID
    POST Terminvereinbarung?locale=de          -> sets the FNS-CSRF cookie
    GET  api/init?applID=...
    GET  api/schlagworte/9?applID=...          -> topics ("ID Austria - Registrierung" = tagId 6)
    GET  api/stellen/9/{tagId}?applID=...      -> police stations offering that topic
    POST api/termine?applID=...                -> available slots for one station

Every API call needs the header ``FNS-CSRFVALUE`` set to the ``FNS-CSRF``
cookie value, otherwise the server answers 403.

Usage:
    python tracker.py            # one scan, then exit
    python tracker.py --loop     # keep scanning until POLL_DURATION_SECONDS is up
    DISTRICTS=20,19,11 python tracker.py

Exit codes: 0 when every scan completed (slots found or not), 1 on any technical
failure, so that a broken scraper turns the GitHub Actions run red instead of
looking green forever.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any
from zoneinfo import ZoneInfo

import requests

BASE_URL = (
    os.environ.get("BASE_URL")
    or "https://citizen.bmi.gv.at/at.gv.bmi.fnsetvweb-p/etv/public/sva"
).rstrip("/")
ENTRY_URL = f"{BASE_URL}/Terminvereinbarung?locale=de"

# Vienna = Bundesland 9. "ID Austria - Registrierung" is the topic we care about.
BUNDESLAND_WIEN = 9
TOPIC = "ID Austria - Registrierung"

MAX_DAYS_AHEAD = int(os.environ.get("MAX_DAYS_AHEAD") or "30")
REQUEST_TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT") or "25")

# Polling loop (only active with --loop, i.e. in CI).
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS") or "300")
POLL_DURATION_SECONDS = int(os.environ.get("POLL_DURATION_SECONDS") or "3300")

STATE_FILE = os.environ.get("STATE_FILE") or ".cache/seen_slots.json"

EMAIL_USER = os.environ.get("EMAIL_USER")
EMAIL_PASS = os.environ.get("EMAIL_PASS")
# `or` instead of a get() default on purpose: GitHub Actions defines the
# variable even when the secret is missing, which would yield an empty string.
NOTIFICATION_TO = os.environ.get("NOTIFICATION_TO") or EMAIL_USER
SEND_TEST_EMAIL = (os.environ.get("SEND_TEST_EMAIL") or "").strip().lower() in {
    "1",
    "true",
    "yes",
}

TIMEZONE = ZoneInfo("Europe/Vienna")
STATION_PREFIX = "Landespolizeidirektion Wien Polizeikommissariat "

# District (Bezirk) -> police station that offers this topic. Only these Vienna
# districts have a dedicated station; the portal does not list the others.
DISTRICT_STATIONS: dict[int, str] = {
    1: "Innere Stadt",
    3: "Landstraße",
    5: "Margareten",
    8: "Josefstadt",
    10: "Favoriten",
    11: "Simmering",
    12: "Meidling",
    15: "Fünfhaus",
    16: "Ottakring",
    19: "Döbling",
    20: "Brigittenau",
    21: "Floridsdorf",
    22: "Donaustadt",
    23: "Liesing",
}


class TrackerError(RuntimeError):
    """Raised when the portal no longer behaves the way this script expects."""


class PortalSessionError(TrackerError):
    """The portal rejected our session (401/403), so a new bootstrap is needed.

    This is fatal for the current scan: retrying another station with the same
    dead cookie would just collect more 403s and report a clean run with zero
    coverage.
    """


def log(message: str) -> None:
    print(message, flush=True)


def short_station_name(name: str) -> str:
    name = (name or "").strip()
    if name.startswith(STATION_PREFIX):
        name = name[len(STATION_PREFIX) :]
    return name.split(" - ")[0].strip() or name


def parse_districts(raw: str) -> set[int]:
    """Parse DISTRICTS, accepting district numbers (1-23) or Vienna postcodes.

    ``"20,19"`` and ``"1200,1190"`` are equivalent. Returns an empty set when
    unset, which means "scan every station".
    """
    if not raw.strip():
        return set()

    supported = ", ".join(str(district) for district in sorted(DISTRICT_STATIONS))
    selected: set[int] = set()

    for token in re.split(r"[,\s;]+", raw.strip()):
        if not token:
            continue
        if not token.isdigit():
            raise TrackerError(f"DISTRICTS: {token!r} is not a number")

        value = int(token)
        if 1 <= value <= 23:
            district = value
        elif 1000 <= value <= 1230 and value % 10 == 0:
            # Vienna postcodes are 10<district>0, e.g. 1200 -> district 20.
            district = value // 10 - 100
        else:
            raise TrackerError(
                f"DISTRICTS: {value} is neither a district (1-23) "
                "nor a Vienna postcode (1010-1230)"
            )

        if district not in DISTRICT_STATIONS:
            raise TrackerError(
                f"DISTRICTS: district {district} has no station for this topic. "
                f"Supported: {supported}"
            )
        selected.add(district)

    return selected


def open_session() -> tuple[requests.Session, str]:
    """Run the two-step bootstrap and return an authenticated API session."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "de-DE,de;q=0.9",
        }
    )

    bootstrap = session.get(ENTRY_URL, timeout=REQUEST_TIMEOUT)
    bootstrap.raise_for_status()
    match = re.search(r'name="applID"\s+value="([^"]+)"', bootstrap.text)
    if not match:
        raise TrackerError(
            "Portal bootstrap changed: no applID on the entry page "
            f"(HTTP {bootstrap.status_code}, {len(bootstrap.text)} bytes)"
        )
    appl_id = match.group(1)

    handshake = session.post(
        ENTRY_URL, data={"applID": appl_id}, timeout=REQUEST_TIMEOUT
    )
    handshake.raise_for_status()
    if "window.applID" not in handshake.text:
        raise TrackerError(
            "Portal handshake failed: expected the SPA shell, got "
            f"{handshake.text[:120]!r}"
        )

    csrf = session.cookies.get("FNS-CSRF")
    if not csrf:
        raise TrackerError("Portal handshake failed: no FNS-CSRF cookie issued")

    session.headers.update(
        {
            "FNS-CSRFVALUE": csrf,
            "FNS-LOCALE": "de",
            "Content-Type": "application/json",
        }
    )
    return session, appl_id


def call_api(
    session: requests.Session,
    appl_id: str,
    method: str,
    path: str,
    payload: Any | None = None,
) -> Any:
    url = f"{BASE_URL}/{path}?applID={appl_id}"
    body = json.dumps(payload) if payload is not None else None

    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            response = session.request(
                method, url, data=body, timeout=REQUEST_TIMEOUT
            )
            if response.status_code in (401, 403):
                # The cookie is dead; retrying with it cannot help.
                raise PortalSessionError(
                    f"{method} {path} -> HTTP {response.status_code}: "
                    f"{response.text[:200]}"
                )
            if response.status_code != 200:
                raise TrackerError(
                    f"{method} {path} -> HTTP {response.status_code}: "
                    f"{response.text[:200]}"
                )
            return response.json()
        except PortalSessionError:
            raise
        except (requests.RequestException, ValueError, TrackerError) as exc:
            last_error = exc
            if attempt == 1:
                log(f"[!] {method} {path} failed ({exc}); retrying once.")
                time.sleep(2)

    raise TrackerError(f"{method} {path} failed: {last_error}") from last_error


def find_topic_id(session: requests.Session, appl_id: str) -> int:
    topics = call_api(session, appl_id, "GET", f"api/schlagworte/{BUNDESLAND_WIEN}")
    if not isinstance(topics, list):
        raise TrackerError(f"Unexpected response for topics: {str(topics)[:200]}")

    for topic in topics:
        if (topic.get("tag") or "").strip().lower() == TOPIC.lower():
            return int(topic["tagId"])

    raise TrackerError(
        f'Topic "{TOPIC}" is not offered in Wien; available: '
        + ", ".join(str(t.get("tag")) for t in topics[:5])
        + " ..."
    )


def find_stations(session: requests.Session, appl_id: str, topic_id: int) -> list[dict]:
    data = call_api(
        session, appl_id, "GET", f"api/stellen/{BUNDESLAND_WIEN}/{topic_id}"
    )
    stations = data.get("stellen") if isinstance(data, dict) else None
    if not stations:
        raise TrackerError("Portal returned no police stations for the topic")

    return [
        {"id": int(station["id"]), "name": short_station_name(station.get("name", ""))}
        for station in stations
    ]


def select_stations(stations: list[dict], districts: set[int]) -> list[dict]:
    if not districts:
        return stations

    wanted = {DISTRICT_STATIONS[district] for district in districts}
    available = {station["name"] for station in stations}
    selected = [station for station in stations if station["name"] in wanted]

    missing = sorted(wanted - available)
    if missing:
        log(f"[!] Portal does not list a station for: {', '.join(missing)}")
    if not selected:
        raise TrackerError(
            "None of the requested districts are offered by the portal "
            f"(requested: {', '.join(sorted(wanted))})"
        )
    return selected


def fetch_slots(
    session: requests.Session, appl_id: str, station_id: int, topic_id: int
) -> list[datetime]:
    """Return the earliest page of published slots for one station.

    The API returns 10 entries per page, sorted ascending, so page 0 always
    holds the next available appointments. Anything not on page 0 is later and
    therefore irrelevant for a short-notice window.
    """
    payload = {
        "bundesland": BUNDESLAND_WIEN,
        "stelle": station_id,
        "tagId": topic_id,
        "anzahl": 1,
        "pagination": 0,
    }
    data = call_api(session, appl_id, "POST", "api/termine", payload)
    if not isinstance(data, list):
        return []

    slots: list[datetime] = []
    for entry in data:
        raw = (entry or {}).get("termin")
        if not raw:
            continue
        try:
            slot = datetime.fromisoformat(raw)
        except ValueError:
            log(f"[-] Unparsable slot timestamp: {raw!r}")
            continue
        if slot.tzinfo is None:
            slot = slot.replace(tzinfo=TIMEZONE)
        slots.append(slot)

    if any(later < earlier for earlier, later in zip(slots, slots[1:])):
        # Page 0 is documented nowhere and empirically sorted ascending. If that
        # ever changes, the 10 entries here are no longer the earliest ones and a
        # short-notice slot could be missed.
        log(
            f"[!] Station {station_id}: slot timestamps are not ascending; "
            "\"earliest page\" assumption may no longer hold."
        )
    return slots


def scan(districts: set[int]) -> dict:
    session, appl_id = open_session()
    topic_id = find_topic_id(session, appl_id)
    stations = select_stations(
        find_stations(session, appl_id, topic_id), districts
    )

    if districts:
        log(
            "[*] Districts: "
            + ", ".join(f"{d}. ({DISTRICT_STATIONS[d]})" for d in sorted(districts))
        )
    log(f'[*] Topic "{TOPIC}" -> tagId {topic_id}')
    log(f"[*] Scanning {len(stations)} Vienna police station(s).")

    now = datetime.now(TIMEZONE)
    cutoff = now + timedelta(days=MAX_DAYS_AHEAD)
    log(f"[*] Window: {now:%Y-%m-%d %H:%M} .. {cutoff:%Y-%m-%d %H:%M} (Vienna)")

    matches: dict[str, list[datetime]] = {}
    earliest: dict[str, datetime] = {}
    failed: list[str] = []

    for station in stations:
        try:
            slots = fetch_slots(session, appl_id, station["id"], topic_id)
        except PortalSessionError:
            # Fatal: every further station would fail the same way, and the scan
            # would look like a clean "no slots" run. Let scan_with_retry
            # rebuild the session instead.
            raise
        except TrackerError as exc:
            failed.append(station["name"])
            log(f"[!] {station['name']}: {exc}")
            continue

        if not slots:
            log(f"[-] {station['name']}: no slots published")
            continue

        earliest[station["name"]] = min(slots)
        inside = sorted(slot for slot in slots if now <= slot <= cutoff)
        if inside:
            matches[station["name"]] = inside
            log(f"[!] {station['name']}: {len(inside)} slot(s) inside the window")
        else:
            log(
                f"[-] {station['name']}: earliest "
                f"{earliest[station['name']]:%Y-%m-%d %H:%M}, outside window"
            )

    if failed and len(failed) == len(stations):
        raise TrackerError(
            f"All {len(stations)} station(s) failed to return slots "
            f"({', '.join(failed)}); treating the scan as unsuccessful"
        )
    if failed:
        log(
            f"[!] {len(failed)} of {len(stations)} station(s) failed "
            f"({', '.join(failed)}); results are incomplete."
        )

    if matches:
        log(f"[!] {sum(len(v) for v in matches.values())} matching slot(s) found.")
    else:
        log(f"[+] No cancellations within the next {MAX_DAYS_AHEAD} days.")

    overall = min(earliest.values()) if earliest else None
    if overall:
        log(f"[*] Earliest slot in scope: {overall:%Y-%m-%d %H:%M}")

    return {
        "matches": matches,
        "earliest": earliest,
        "failed": failed,
        "now": now,
        "cutoff": cutoff,
        "stations": len(stations),
    }


def slot_key(station: str, slot: datetime) -> str:
    return f"{station}|{slot.isoformat()}"


def load_seen() -> set[str]:
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        log(f"[!] Ignoring unreadable state file {STATE_FILE}: {exc}")
        return set()

    seen = data.get("seen") if isinstance(data, dict) else None
    return set(seen) if isinstance(seen, list) else set()


def save_seen(keys: set[str]) -> None:
    directory = os.path.dirname(STATE_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "updated": datetime.now(TIMEZONE).isoformat(timespec="seconds"),
                "seen": sorted(keys),
            },
            handle,
            indent=2,
        )
    os.replace(tmp, STATE_FILE)


def send_email(subject: str, body: str) -> None:
    if not EMAIL_USER or not EMAIL_PASS:
        raise TrackerError("EMAIL_USER / EMAIL_PASS are not configured")
    if not NOTIFICATION_TO:
        raise TrackerError("NOTIFICATION_TO is not configured and EMAIL_USER is empty")

    message = MIMEMultipart()
    message["From"] = f"ID Austria Tracker <{EMAIL_USER}>"
    message["To"] = NOTIFICATION_TO
    message["Subject"] = subject
    message.attach(MIMEText(body, "plain", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=REQUEST_TIMEOUT) as server:
        server.login(EMAIL_USER, EMAIL_PASS)
        server.send_message(message)


def build_alert(
    result: dict, matches: dict[str, list[datetime]], repeats: int
) -> tuple[str, str]:
    total = sum(len(slots) for slots in matches.values())

    lines: list[str] = [
        f"{total} new ID Austria appointment(s) inside the next "
        f"{MAX_DAYS_AHEAD} days are available right now.",
        "",
    ]
    for station, slots in sorted(matches.items(), key=lambda item: min(item[1])):
        lines.append(station)
        for slot in slots:
            lines.append(f"  - {slot:%a %d.%m.%Y %H:%M}")
        lines.append("")

    lines.append(f"Book here: {ENTRY_URL}")

    overall = min(result["earliest"].values()) if result["earliest"] else None
    if overall:
        lines.append("")
        lines.append(
            "Earliest slot in scope right now: "
            f"{overall:%d.%m.%Y %H:%M}."
        )
    if repeats:
        lines.append(
            f"({repeats} further slot(s) were already reported earlier and are "
            "still open.)"
        )

    subject = f"\u26a1 ID Austria: {total} new slot(s) within {MAX_DAYS_AHEAD} days"
    return subject, "\n".join(lines)


def build_test_email(result: dict) -> tuple[str, str]:
    overall = min(result["earliest"].values()) if result["earliest"] else None
    lines = [
        "This is a test notification from the ID Austria slot tracker.",
        "",
        "If you can read this, the following all work:",
        "  - the portal bootstrap and JSON API",
        "  - scanning the configured police stations",
        f"  - sending mail via Gmail SMTP to {NOTIFICATION_TO}",
        "",
        f"Stations scanned: {result['stations']}",
        f"Slot window: the next {MAX_DAYS_AHEAD} days",
        f"Stations with availability: {len(result['earliest'])}",
        (
            f"Earliest slot in scope: {overall:%d.%m.%Y %H:%M}"
            if overall
            else "Earliest slot in scope: none published"
        ),
    ]
    return "ID Austria Tracker - test notification", "\n".join(lines)


def handle_result(result: dict, seen: set[str]) -> set[str]:
    if SEND_TEST_EMAIL:
        subject, body = build_test_email(result)
        send_email(subject, body)
        log("[+] Test email sent.")
        return seen

    current = {
        slot_key(station, slot)
        for station, slots in result["matches"].items()
        for slot in slots
    }

    new = current - seen
    if not new:
        if current:
            log(f"[+] {len(current)} matching slot(s) already alerted; nothing new.")
        return current

    new_matches = {
        station: [slot for slot in slots if slot_key(station, slot) in new]
        for station, slots in result["matches"].items()
    }
    new_matches = {k: v for k, v in new_matches.items() if v}

    subject, body = build_alert(result, new_matches, repeats=len(current) - len(new))
    send_email(subject, body)
    log(f"[+] Alert sent for {len(new)} new slot(s).")
    return current


def scan_with_retry(districts: set[int], max_attempts: int = 2) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return scan(districts)
        except (TrackerError, requests.RequestException) as exc:
            last_error = exc
            log(f"[!] Attempt {attempt}/{max_attempts} failed: {exc}")
            if attempt < max_attempts:
                time.sleep(5)
    raise TrackerError(
        f"Portal scan failed after {max_attempts} attempts: {last_error}"
    )


def log_load(station_count: int) -> None:
    per_scan = station_count + 4
    per_day = per_scan * (86_400 // max(POLL_INTERVAL_SECONDS, 1))
    log(f"[*] Load: ~{per_scan} requests/scan, up to ~{per_day}/day.")
    if POLL_INTERVAL_SECONDS > 0:
        # The loop breaks once the remaining time is under one interval, so the
        # number of scans is ceil(duration / interval), not that plus one.
        checks = max(1, -(-POLL_DURATION_SECONDS // POLL_INTERVAL_SECONDS))
        log(f"[*] Loop: up to {checks} check(s) per run.")
    if per_day > 3_000:
        log(
            "[!] That is a lot of load for a public portal. Set DISTRICTS to the "
            "districts you would actually travel to."
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Watch the Vienna BMI portal for short-notice ID Austria slots."
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help=(
            "keep scanning every POLL_INTERVAL_SECONDS until "
            "POLL_DURATION_SECONDS is up (used by CI)"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # A test email run is always a single pass.
    loop = args.loop and not SEND_TEST_EMAIL

    try:
        districts = parse_districts(os.environ.get("DISTRICTS") or "")
    except TrackerError as exc:
        log(f"[!] {exc}")
        return 1

    seen = load_seen()
    successful = 0
    failed = 0
    deadline = time.monotonic() + POLL_DURATION_SECONDS if loop else None
    iteration = 0

    while True:
        iteration += 1
        try:
            result = scan_with_retry(districts)
            if iteration == 1 and loop:
                log_load(result["stations"])
            seen = handle_result(result, seen)
            save_seen(seen)
            successful += 1
        except TrackerError as exc:
            log(f"[!] {exc}")
            failed += 1

        if deadline is None:
            break

        remaining = deadline - time.monotonic()
        if remaining <= POLL_INTERVAL_SECONDS:
            log("[*] Run window elapsed, finishing.")
            break

        log(f"[*] Next scan in {POLL_INTERVAL_SECONDS}s ({int(remaining)}s left).")
        try:
            time.sleep(POLL_INTERVAL_SECONDS)
        except KeyboardInterrupt:
            log("[*] Interrupted, finishing.")
            break

    if successful == 0:
        log("[!] No scan completed successfully; failing the run.")
        return 1
    if failed:
        # A single transient blip should not turn an otherwise covered run red,
        # but it must stay visible in the log.
        log(
            f"[!] {failed} of {successful + failed} scan(s) failed; "
            f"{successful} succeeded, continuing."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
