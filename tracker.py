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

Exit codes: 0 when the scan completed (slots found or not), 1 on any technical
failure, so that a broken scraper turns the GitHub Actions run red instead of
looking green forever.
"""

from __future__ import annotations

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


class TrackerError(RuntimeError):
    """Raised when the portal no longer behaves the way this script expects."""


def log(message: str) -> None:
    print(message, flush=True)


def short_station_name(name: str) -> str:
    name = (name or "").strip()
    if name.startswith(STATION_PREFIX):
        name = name[len(STATION_PREFIX) :]
    return name.split(" - ")[0].strip() or name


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
            if response.status_code != 200:
                raise TrackerError(
                    f"{method} {path} -> HTTP {response.status_code}: "
                    f"{response.text[:200]}"
                )
            return response.json()
        except (requests.RequestException, ValueError, TrackerError) as exc:
            last_error = exc
            if attempt == 1:
                time.sleep(2)

    raise TrackerError(f"{method} {path} failed: {last_error}") from last_error


def find_topic_id(session: requests.Session, appl_id: str) -> int:
    topics = call_api(session, appl_id, "GET", f"api/schlagworte/{BUNDESLAND_WIEN}")
    if not isinstance(topics, list):
        raise TrackerError(f"Unexpected response for topics: {topics!r:.200}")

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
    return slots


def scan() -> dict:
    session, appl_id = open_session()
    topic_id = find_topic_id(session, appl_id)
    stations = find_stations(session, appl_id, topic_id)

    log(f'[*] Topic "{TOPIC}" -> tagId {topic_id}')
    log(f"[*] Scanning {len(stations)} Vienna police stations.")

    now = datetime.now(TIMEZONE)
    cutoff = now + timedelta(days=MAX_DAYS_AHEAD)
    log(f"[*] Window: {now:%Y-%m-%d %H:%M} .. {cutoff:%Y-%m-%d %H:%M} (Vienna)")

    matches: dict[str, list[datetime]] = {}
    earliest: dict[str, datetime] = {}

    for station in stations:
        try:
            slots = fetch_slots(session, appl_id, station["id"], topic_id)
        except TrackerError as exc:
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

    if matches:
        log(f"[!] {sum(len(v) for v in matches.values())} matching slot(s) found.")
    else:
        log(f"[+] No cancellations within the next {MAX_DAYS_AHEAD} days.")

    overall = min(earliest.values()) if earliest else None
    if overall:
        log(f"[*] Earliest slot anywhere in Vienna: {overall:%Y-%m-%d %H:%M}")

    return {"matches": matches, "earliest": earliest, "now": now, "cutoff": cutoff}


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

    with smtplib.SMTP_SSL(
        "smtp.gmail.com", 465, timeout=REQUEST_TIMEOUT
    ) as server:
        server.login(EMAIL_USER, EMAIL_PASS)
        server.send_message(message)


def build_alert(result: dict) -> tuple[str, str]:
    matches: dict[str, list[datetime]] = result["matches"]
    total = sum(len(slots) for slots in matches.values())

    lines: list[str] = [
        f"{total} ID Austria appointment(s) inside the next "
        f"{MAX_DAYS_AHEAD} days are available right now.",
        "",
    ]
    for station, slots in sorted(
        matches.items(), key=lambda item: min(item[1])
    ):
        lines.append(f"{station}")
        for slot in slots:
            lines.append(f"  - {slot:%a %d.%m.%Y %H:%M}")
        lines.append("")

    lines.append(f"Book here: {ENTRY_URL}")

    overall = min(result["earliest"].values()) if result["earliest"] else None
    if overall:
        lines.append("")
        lines.append(
            f"For reference, the earliest slot anywhere in Vienna is currently "
            f"{overall:%d.%m.%Y %H:%M}."
        )

    subject = f"\u26a1 ID Austria: {total} slot(s) within {MAX_DAYS_AHEAD} days"
    return subject, "\n".join(lines)


def build_test_email(result: dict) -> tuple[str, str]:
    overall = min(result["earliest"].values()) if result["earliest"] else None
    lines = [
        "This is a test notification from the ID Austria slot tracker.",
        "",
        "If you can read this, the following all work:",
        "  - the portal bootstrap and JSON API",
        "  - scanning every Vienna police station",
        f"  - sending mail via Gmail SMTP to {NOTIFICATION_TO}",
        "",
        f"Edited window: the next {MAX_DAYS_AHEAD} days.",
        f"Stations returning availability: {len(result['earliest'])}",
        (
            f"Earliest slot anywhere in Vienna: {overall:%d.%m.%Y %H:%M}"
            if overall
            else "Earliest slot anywhere in Vienna: none published"
        ),
    ]
    return "ID Austria Tracker - test notification", "\n".join(lines)


def scan_with_retry(max_attempts: int = 2) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return scan()
        except (TrackerError, requests.RequestException) as exc:
            last_error = exc
            log(f"[!] Attempt {attempt}/{max_attempts} failed: {exc}")
            if attempt < max_attempts:
                time.sleep(5)
    raise TrackerError(
        f"Portal scan failed after {max_attempts} attempts: {last_error}"
    )


def main() -> int:
    try:
        result = scan_with_retry()

        if SEND_TEST_EMAIL:
            subject, body = build_test_email(result)
            send_email(subject, body)
            log("[+] Test email sent.")
            return 0

        if not result["matches"]:
            return 0

        subject, body = build_alert(result)
        send_email(subject, body)
        log("[+] Alert email sent.")
        return 0

    except TrackerError as exc:
        log(f"[!] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
