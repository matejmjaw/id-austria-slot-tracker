"""Offline unit tests for tracker.py.

These never touch the network or SMTP: every test either exercises a pure
function or replaces the portal/mail calls with fakes.
"""

from __future__ import annotations

import io
import json
import smtplib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tracker  # noqa: E402  (path setup must come first)


def make_result(
    matches: dict[str, list[datetime]], failed: list[str] | None = None
) -> dict:
    return {
        "matches": matches,
        "earliest": {station: min(slots) for station, slots in matches.items()},
        "failed": list(failed or []),
        "now": datetime.now(tracker.TIMEZONE),
        "cutoff": datetime.now(tracker.TIMEZONE)
        + timedelta(days=tracker.MAX_DAYS_AHEAD),
        "stations": len(matches) + len(failed or []),
    }


class ParseDistrictsTest(unittest.TestCase):
    def test_district_numbers(self):
        self.assertEqual(tracker.parse_districts("20,19,11"), {11, 19, 20})

    def test_postcodes_match_district_numbers(self):
        self.assertEqual(
            tracker.parse_districts("1200,1190,1110"),
            tracker.parse_districts("20,19,11"),
        )

    def test_leading_zeros(self):
        self.assertEqual(tracker.parse_districts("03, 08"), {3, 8})

    def test_mixed_separators(self):
        self.assertEqual(tracker.parse_districts("1;3 5\n8"), {1, 3, 5, 8})

    def test_empty_means_every_station(self):
        for raw in ("", "   "):
            self.assertEqual(tracker.parse_districts(raw), set())

    def test_every_supported_district_is_accepted(self):
        raw = ",".join(str(d) for d in tracker.DISTRICT_STATIONS)
        self.assertEqual(tracker.parse_districts(raw), set(tracker.DISTRICT_STATIONS))

    def test_rejects_district_without_a_station(self):
        with self.assertRaises(tracker.TrackerError):
            tracker.parse_districts("2")

    def test_rejects_invalid_values(self):
        for raw in ("99", "1234", "1000", "abc", "-1"):
            with self.subTest(raw=raw):
                with self.assertRaises(tracker.TrackerError):
                    tracker.parse_districts(raw)


class StationNameTest(unittest.TestCase):
    def test_strips_the_long_prefix(self):
        name = (
            "Landespolizeidirektion Wien Polizeikommissariat Brigittenau - "
            "Verwaltungspolizei und innere Organisation"
        )
        self.assertEqual(tracker.short_station_name(name), "Brigittenau")

    def test_unexpected_name_is_returned_as_is(self):
        self.assertEqual(tracker.short_station_name(" Ein anderes Büro "), "Ein anderes Büro")

    def test_empty_name_does_not_crash(self):
        self.assertEqual(tracker.short_station_name(""), "")


class SlotKeyTest(unittest.TestCase):
    def test_key_is_stable_and_distinguishes_slots(self):
        slot = datetime(2027, 4, 20, 10, 45, tzinfo=tracker.TIMEZONE)
        self.assertEqual(
            tracker.slot_key("Brigittenau", slot),
            "Brigittenau|2027-04-20T10:45:00+02:00",
        )
        self.assertNotEqual(
            tracker.slot_key("Brigittenau", slot),
            tracker.slot_key("Döbling", slot),
        )
        self.assertNotEqual(
            tracker.slot_key("Brigittenau", slot),
            tracker.slot_key("Brigittenau", slot + timedelta(minutes=15)),
        )


class SelectStationsTest(unittest.TestCase):
    stations = [
        {"id": 1, "name": "Landstraße"},
        {"id": 2, "name": "Josefstadt"},
        {"id": 3, "name": "Brigittenau"},
    ]

    def test_empty_selection_keeps_every_station(self):
        self.assertEqual(
            tracker.select_stations(self.stations, set()), self.stations
        )

    def test_filters_by_district(self):
        selected = tracker.select_stations(self.stations, {20})
        self.assertEqual([s["name"] for s in selected], ["Brigittenau"])

    def test_raises_when_nothing_matches(self):
        # District 22 is supported by the tracker but missing from the payload.
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(tracker.TrackerError):
                tracker.select_stations(self.stations, {22})

    def test_raises_when_one_requested_district_is_missing(self):
        # District 3 matches, 22 does not: refusing keeps coverage honest rather
        # than silently scanning a subset.
        with self.assertRaises(tracker.TrackerError) as ctx:
            tracker.select_stations(self.stations, {3, 22})
        self.assertIn("Donaustadt", str(ctx.exception))


class FetchSlotsTest(unittest.TestCase):
    def _fetch(self, payload):
        with mock.patch.object(tracker, "call_api", return_value=payload):
            return tracker.fetch_slots(mock.Mock(), "appl", 2276, 6)

    def test_parses_iso_timestamps_in_order(self):
        slots = self._fetch(
            [
                {"termin": "2027-04-20T10:45:00+02:00"},
                {"termin": "2027-04-21T10:45:00+02:00"},
            ]
        )
        self.assertEqual([slot.day for slot in slots], [20, 21])
        self.assertTrue(all(slot.tzinfo is not None for slot in slots))

    def test_naive_timestamp_is_localised_to_vienna(self):
        (slot,) = self._fetch([{"termin": "2027-04-20T10:45:00"}])
        self.assertEqual(slot.tzinfo, tracker.TIMEZONE)

    def test_empty_list_means_no_slots(self):
        self.assertEqual(self._fetch([]), [])

    def test_null_payload_means_no_slots(self):
        self.assertEqual(self._fetch(None), [])

    def test_non_list_payload_raises_instead_of_looking_empty(self):
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(tracker.TrackerError):
                self._fetch({"termine": [{"termin": "2027-04-20T10:45:00+02:00"}]})

    def test_entry_without_timestamp_raises(self):
        for payload in ([{}], [{"termin": None}], [{"x": 1}], ["2027-04-20T10:45:00+02:00"]):
            with self.subTest(payload=payload):
                with self.assertRaises(tracker.TrackerError):
                    self._fetch(payload)

    def test_unparsable_timestamp_raises(self):
        with self.assertRaises(tracker.TrackerError):
            self._fetch([{"termin": "not-a-date"}])

    def test_non_ascending_page_raises(self):
        with self.assertRaises(tracker.TrackerError) as ctx:
            self._fetch(
                [
                    {"termin": "2027-05-01T09:00:00+02:00"},
                    {"termin": "2027-04-01T09:00:00+02:00"},
                ]
            )
        self.assertIn("not ascending", str(ctx.exception))

    def test_equal_timestamps_are_allowed(self):
        slot = {"termin": "2027-04-20T10:45:00+02:00"}
        self.assertEqual(len(self._fetch([slot, dict(slot)])), 2)


class CallApiTest(unittest.TestCase):
    class FakeResponse:
        def __init__(self, status, payload=None, text=""):
            self.status_code = status
            self._payload = payload
            self.text = text

        def json(self):
            if self._payload is None:
                raise ValueError("no json body")
            return self._payload

    class FakeSession:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            return self.responses.pop(0)

    def test_403_is_fatal_and_not_retried(self):
        session = self.FakeSession([self.FakeResponse(403, text="forbidden")])
        with self.assertRaises(tracker.PortalSessionError):
            tracker.call_api(session, "appl", "POST", "api/termine", {})
        self.assertEqual(session.calls, 1)

    def test_401_is_fatal_and_not_retried(self):
        session = self.FakeSession([self.FakeResponse(401, text="expired")])
        with self.assertRaises(tracker.PortalSessionError):
            tracker.call_api(session, "appl", "GET", "api/stellen/9/6")
        self.assertEqual(session.calls, 1)

    def test_server_error_is_retried_then_raised_as_plain_error(self):
        session = self.FakeSession(
            [self.FakeResponse(500, text="boom"), self.FakeResponse(500, text="boom")]
        )
        with mock.patch.object(tracker.time, "sleep"), redirect_stdout(io.StringIO()):
            with self.assertRaises(tracker.TrackerError) as ctx:
                tracker.call_api(session, "appl", "GET", "api/x")
        self.assertEqual(session.calls, 2)
        self.assertNotIsInstance(ctx.exception, tracker.PortalSessionError)

    def test_server_error_then_success(self):
        session = self.FakeSession(
            [self.FakeResponse(500, text="boom"), self.FakeResponse(200, [1, 2])]
        )
        with mock.patch.object(tracker.time, "sleep"), redirect_stdout(io.StringIO()):
            self.assertEqual(tracker.call_api(session, "appl", "GET", "api/x"), [1, 2])


class ScanFailureTest(unittest.TestCase):
    stations = [{"id": 1, "name": "Landstraße"}, {"id": 2, "name": "Brigittenau"}]

    def setUp(self):
        for patcher in (
            mock.patch.object(
                tracker, "open_session", return_value=(mock.Mock(), "appl")
            ),
            mock.patch.object(tracker, "find_topic_id", return_value=6),
            mock.patch.object(tracker, "find_stations", return_value=self.stations),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_partial_station_failure_is_reported_but_tolerated(self):
        def fake_fetch(session, appl_id, station_id, topic_id):
            if station_id == 2:
                raise tracker.TrackerError("station exploded")
            return [datetime.now(tracker.TIMEZONE) + timedelta(days=1)]

        with mock.patch.object(tracker, "fetch_slots", fake_fetch), redirect_stdout(
            io.StringIO()
        ):
            result = tracker.scan(set())

        self.assertEqual(result["failed"], ["Brigittenau"])
        self.assertIn("Landstraße", result["matches"])

    def test_all_stations_failing_raises_instead_of_reporting_no_slots(self):
        with mock.patch.object(
            tracker, "fetch_slots", side_effect=tracker.TrackerError("boom")
        ), redirect_stdout(io.StringIO()):
            with self.assertRaises(tracker.TrackerError) as ctx:
                tracker.scan(set())

        self.assertIn("All 2 station", str(ctx.exception))

    def test_expired_session_stops_the_scan_immediately(self):
        called: list[int] = []

        def fake_fetch(session, appl_id, station_id, topic_id):
            called.append(station_id)
            raise tracker.PortalSessionError("HTTP 403")

        with mock.patch.object(tracker, "fetch_slots", fake_fetch), redirect_stdout(
            io.StringIO()
        ):
            with self.assertRaises(tracker.PortalSessionError):
                tracker.scan(set())

        self.assertEqual(called, [1])


class HandleResultTest(unittest.TestCase):
    def setUp(self):
        self.sent: list[tuple[str, str]] = []
        for patcher in (
            mock.patch.object(
                tracker, "send_email", lambda subject, body: self.sent.append((subject, body))
            ),
            mock.patch.object(tracker, "SEND_TEST_EMAIL", False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_first_scan_alerts_once(self):
        result = make_result(
            {
                "Brigittenau": [datetime(2027, 4, 29, 9, 15, tzinfo=tracker.TIMEZONE)],
                "Döbling": [datetime(2027, 5, 4, 9, 0, tzinfo=tracker.TIMEZONE)],
            }
        )
        seen = tracker.handle_result(result, set())
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(seen), 2)
        self.assertIn("2 new slot(s)", self.sent[0][0])

    def test_identical_rescan_sends_nothing(self):
        slot = datetime(2027, 4, 29, 9, 15, tzinfo=tracker.TIMEZONE)
        result = make_result({"Brigittenau": [slot]})
        seen = tracker.handle_result(result, set())
        with redirect_stdout(io.StringIO()) as out:
            seen = tracker.handle_result(result, seen)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("already alerted", out.getvalue())

    def test_vanished_then_reappeared_slot_alerts_again(self):
        first = datetime(2027, 4, 29, 9, 15, tzinfo=tracker.TIMEZONE)
        second = datetime(2027, 4, 30, 9, 0, tzinfo=tracker.TIMEZONE)
        both = make_result({"Brigittenau": [first, second]})
        only_second = make_result({"Brigittenau": [second]})

        seen = tracker.handle_result(both, tracker.handle_result(both, set()))
        self.assertEqual(len(self.sent), 1)

        seen = tracker.handle_result(only_second, seen)
        self.assertEqual(len(self.sent), 1)

        with redirect_stdout(io.StringIO()):
            tracker.handle_result(both, seen)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("1 new slot(s)", self.sent[-1][0])

    def test_no_matches_sends_nothing(self):
        seen = tracker.handle_result(make_result({}), set())
        self.assertEqual(self.sent, [])
        self.assertEqual(seen, set())

    def test_failed_station_keeps_its_keys_to_avoid_duplicate_alerts(self):
        slot = datetime(2027, 4, 29, 9, 15, tzinfo=tracker.TIMEZONE)
        good = make_result({"Brigittenau": [slot], "Döbling": [slot]})
        seen = tracker.handle_result(good, set())
        self.assertEqual(len(self.sent), 1)

        # Döbling fails, so its slot was not observed: it must stay "seen".
        partial = make_result({"Brigittenau": [slot]}, failed=["Döbling"])
        seen = tracker.handle_result(partial, seen)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(
            seen,
            {
                tracker.slot_key("Brigittenau", slot),
                tracker.slot_key("Döbling", slot),
            },
        )

        # Recovery must not re-alert the same appointments.
        tracker.handle_result(good, seen)
        self.assertEqual(len(self.sent), 1)

    def test_withdrawn_slot_on_a_healthy_station_is_pruned_and_re_alerts(self):
        first = datetime(2027, 4, 29, 9, 15, tzinfo=tracker.TIMEZONE)
        second = datetime(2027, 4, 30, 9, 0, tzinfo=tracker.TIMEZONE)
        both = make_result({"Brigittenau": [first, second]})
        seen = tracker.handle_result(both, set())
        # The station was scanned fine and only `second` is left: `first` is gone.
        seen = tracker.handle_result(make_result({"Brigittenau": [second]}), seen)
        self.assertNotIn(tracker.slot_key("Brigittenau", first), seen)
        tracker.handle_result(both, seen)
        self.assertEqual(len(self.sent), 2)

    def test_test_email_bypasses_dedupe(self):
        with mock.patch.object(tracker, "SEND_TEST_EMAIL", True):
            result = make_result({})
            tracker.handle_result(result, set())
            tracker.handle_result(result, set())
        self.assertEqual(len(self.sent), 2)
        self.assertIn("test notification", self.sent[0][0])


class MainExitCodeTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(tracker, "load_seen", return_value=set()),
            mock.patch.object(tracker, "save_seen"),
            mock.patch.object(tracker, "SEND_TEST_EMAIL", False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_successful_single_scan_exits_zero(self):
        with mock.patch.object(
            tracker, "scan_with_retry", return_value=make_result({})
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(tracker.main([]), 0)

    def test_total_failure_exits_one(self):
        with mock.patch.object(
            tracker, "scan_with_retry", side_effect=tracker.TrackerError("portal down")
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(tracker.main([]), 1)

    def test_transient_failure_does_not_poison_the_run(self):
        calls: list[int] = []

        def fake_scan(districts):
            calls.append(1)
            if len(calls) == 1:
                raise tracker.TrackerError("blip")
            return make_result({})

        with mock.patch.object(tracker, "scan_with_retry", fake_scan), mock.patch.object(
            tracker.time, "monotonic", side_effect=[0, 0, 10]
        ), mock.patch.object(
            tracker, "POLL_INTERVAL_SECONDS", 0
        ), mock.patch.object(
            tracker.time, "sleep"
        ), mock.patch.object(
            tracker, "POLL_DURATION_SECONDS", 10
        ), redirect_stdout(
            io.StringIO()
        ):
            self.assertEqual(tracker.main(["--loop"]), 0)

        self.assertEqual(len(calls), 2)

    def test_incomplete_final_scan_fails_the_run(self):
        result = make_result(
            {"Brigittenau": [datetime.now(tracker.TIMEZONE) + timedelta(days=1)]},
            failed=["Döbling"],
        )
        with mock.patch.object(
            tracker, "scan_with_retry", return_value=result
        ), mock.patch.object(tracker, "send_email"), redirect_stdout(io.StringIO()):
            self.assertEqual(tracker.main([]), 1)

    def test_incomplete_earlier_scan_does_not_poison_a_complete_finish(self):
        calls: list[int] = []

        def fake_scan(districts):
            calls.append(1)
            if len(calls) == 1:
                return make_result({}, failed=["Döbling"])
            return make_result({})

        with mock.patch.object(tracker, "scan_with_retry", fake_scan), mock.patch.object(
            tracker.time, "monotonic", side_effect=[0, 0, 10]
        ), mock.patch.object(
            tracker, "POLL_INTERVAL_SECONDS", 0
        ), mock.patch.object(
            tracker.time, "sleep"
        ), mock.patch.object(
            tracker, "POLL_DURATION_SECONDS", 10
        ), redirect_stdout(
            io.StringIO()
        ):
            self.assertEqual(tracker.main(["--loop"]), 0)

        self.assertEqual(len(calls), 2)

    def test_test_email_forces_a_single_pass(self):
        calls: list[int] = []

        def fake_scan(districts):
            calls.append(1)
            return make_result({})

        with mock.patch.object(tracker, "scan_with_retry", fake_scan), mock.patch.object(
            tracker, "send_email"
        ), mock.patch.object(tracker, "SEND_TEST_EMAIL", True), mock.patch.object(
            tracker, "POLL_INTERVAL_SECONDS", 0
        ), mock.patch.object(
            tracker, "POLL_DURATION_SECONDS", 1
        ), redirect_stdout(
            io.StringIO()
        ):
            self.assertEqual(tracker.main(["--loop"]), 0)

        self.assertEqual(len(calls), 1)

    def test_invalid_districts_exit_one_without_scanning(self):
        with mock.patch.dict("os.environ", {"DISTRICTS": "99"}), mock.patch.object(
            tracker, "scan_with_retry"
        ) as scan_mock, redirect_stdout(io.StringIO()):
            self.assertEqual(tracker.main([]), 1)
        scan_mock.assert_not_called()

    def test_alert_failure_exits_one(self):
        result = make_result(
            {"Brigittenau": [datetime.now(tracker.TIMEZONE) + timedelta(days=1)]}
        )
        with mock.patch.object(
            tracker, "scan_with_retry", return_value=result
        ), mock.patch.object(
            tracker, "send_email", side_effect=tracker.TrackerError("smtp down")
        ), redirect_stdout(
            io.StringIO()
        ):
            self.assertEqual(tracker.main([]), 1)


class SendEmailTest(unittest.TestCase):
    def _send_with(self, server):
        with mock.patch.object(
            tracker, "EMAIL_USER", "tracker@example.com"
        ), mock.patch.object(
            tracker, "EMAIL_PASS", "app-password"
        ), mock.patch.object(
            tracker, "NOTIFICATION_TO", "me@example.com"
        ), mock.patch.object(
            tracker.smtplib, "SMTP_SSL", server
        ):
            tracker.send_email("subject", "body")

    def test_missing_credentials_raise(self):
        with mock.patch.object(tracker, "EMAIL_USER", ""), mock.patch.object(
            tracker, "EMAIL_PASS", ""
        ):
            with self.assertRaises(tracker.TrackerError):
                tracker.send_email("subject", "body")

    def test_smtp_exception_becomes_a_tracker_error(self):
        class Boom:
            def __init__(self, *args, **kwargs):
                raise smtplib.SMTPAuthenticationError(535, b"nope")

        with self.assertRaises(tracker.TrackerError) as ctx:
            self._send_with(Boom)
        self.assertIn("SMTP send failed", str(ctx.exception))

    def test_socket_error_becomes_a_tracker_error(self):
        class Boom:
            def __init__(self, *args, **kwargs):
                raise OSError("network unreachable")

        with self.assertRaises(tracker.TrackerError):
            self._send_with(Boom)


class OpenSessionTest(unittest.TestCase):
    """The bootstrap is the most drift-prone code path, so pin it down."""

    PAGE = '<input type="hidden" name="applID" value="appl-123">'
    SHELL = "<script>window.applID = 'appl-123';</script>"

    class Response:
        def __init__(self, text, status=200):
            self.text = text
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

    class Session:
        def __init__(self, page, shell, cookie="csrf-value"):
            self.headers: dict[str, str] = {}
            self.cookies = {"FNS-CSRF": cookie} if cookie else {}
            self._page = page
            self._shell = shell
            self.posts: list[dict] = []

        def get(self, *args, **kwargs):
            return self._page

        def post(self, *args, **kwargs):
            self.posts.append(kwargs.get("data") or {})
            return self._shell

    def _open(self, page, shell, cookie="csrf-value"):
        fake = self.Session(
            self.Response(page), self.Response(shell), cookie=cookie
        )
        with mock.patch.object(tracker.requests, "Session", lambda: fake):
            return tracker.open_session(), fake

    def test_bootstrap_extracts_applid_and_csrf(self):
        (session, appl_id), fake = self._open(self.PAGE, self.SHELL)
        self.assertEqual(appl_id, "appl-123")
        self.assertEqual(fake.posts, [{"applID": "appl-123"}])
        self.assertEqual(session.headers["FNS-CSRFVALUE"], "csrf-value")

    def test_attribute_order_is_not_assumed(self):
        page = '<input type="hidden" value="appl-456" name="applID">'
        (_, appl_id), _ = self._open(page, self.SHELL)
        self.assertEqual(appl_id, "appl-456")

    def test_missing_applid_fails_loudly(self):
        with self.assertRaises(tracker.TrackerError):
            self._open("<html>no hidden field</html>", self.SHELL)

    def test_missing_spa_shell_fails_loudly(self):
        with self.assertRaises(tracker.TrackerError):
            self._open(self.PAGE, "<html>unexpected</html>")

    def test_missing_csrf_cookie_fails_loudly(self):
        with self.assertRaises(tracker.TrackerError):
            self._open(self.PAGE, self.SHELL, cookie=None)


class StateFileTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "nested" / "seen_slots.json")
        patcher = mock.patch.object(tracker, "STATE_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_file_is_an_empty_set(self):
        self.assertEqual(tracker.load_seen(), set())

    def test_round_trip(self):
        keys = {"Brigittenau|2027-04-29T09:15:00+02:00"}
        tracker.save_seen(keys)
        self.assertEqual(tracker.load_seen(), keys)
        data = json.loads(Path(self.path).read_text(encoding="utf-8"))
        self.assertEqual(data["seen"], sorted(keys))
        self.assertIn("updated", data)

    def test_corrupt_file_is_ignored_with_a_log_line(self):
        Path(self.path).parent.mkdir(parents=True)
        Path(self.path).write_text("{not json", encoding="utf-8")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(tracker.load_seen(), set())
        self.assertIn("Ignoring unreadable state file", out.getvalue())

    def test_write_failure_raises_a_tracker_error(self):
        with mock.patch.object(
            tracker.os, "replace", side_effect=OSError("read-only file system")
        ):
            with self.assertRaises(tracker.TrackerError) as ctx:
                tracker.save_seen({"key"})
        self.assertIn("Could not write state file", str(ctx.exception))


class BuildAlertTest(unittest.TestCase):
    def test_uses_the_earliest_slot_inside_the_window(self):
        inside = datetime(2027, 4, 20, 10, 45, tzinfo=tracker.TIMEZONE)
        result = make_result({"Brigittenau": [inside]})
        # The earliest *published* slot can be far outside the alert window.
        result["earliest"]["Brigittenau"] = datetime(
            2027, 1, 5, 8, 0, tzinfo=tracker.TIMEZONE
        )

        subject, body = tracker.build_alert(result, {"Brigittenau": [inside]}, 0)

        self.assertIn("20.04.2027 10:45", body)
        self.assertNotIn("05.01.2027", body)
        self.assertIn("1 new slot(s)", subject)

    def test_mentions_slots_reported_earlier_and_still_open(self):
        slot = datetime(2027, 4, 20, 10, 45, tzinfo=tracker.TIMEZONE)
        _, body = tracker.build_alert(
            make_result({"Brigittenau": [slot]}), {"Brigittenau": [slot]}, 3
        )
        self.assertIn("3 further slot(s)", body)


class ShapeDriftTest(unittest.TestCase):
    def test_topic_without_tagid_raises(self):
        payload = [{"tag": tracker.TOPIC}]
        with mock.patch.object(tracker, "call_api", return_value=payload):
            with self.assertRaises(tracker.TrackerError):
                tracker.find_topic_id(mock.Mock(), "appl")

    def test_non_object_topic_entries_are_skipped(self):
        payload = ["junk", {"tag": tracker.TOPIC, "tagId": "6"}]
        with mock.patch.object(tracker, "call_api", return_value=payload):
            self.assertEqual(tracker.find_topic_id(mock.Mock(), "appl"), 6)

    def test_topic_not_offered_raises(self):
        payload = [{"tag": "Something else", "tagId": 1}]
        with mock.patch.object(tracker, "call_api", return_value=payload):
            with self.assertRaises(tracker.TrackerError):
                tracker.find_topic_id(mock.Mock(), "appl")

    def test_stations_without_stellen_raise(self):
        with mock.patch.object(tracker, "call_api", return_value={"nope": []}):
            with self.assertRaises(tracker.TrackerError):
                tracker.find_stations(mock.Mock(), "appl", 6)

    def test_station_entry_without_id_raises(self):
        payload = {"stellen": [{"name": "Brigittenau"}]}
        with mock.patch.object(tracker, "call_api", return_value=payload):
            with self.assertRaises(tracker.TrackerError):
                tracker.find_stations(mock.Mock(), "appl", 6)

    def test_station_names_are_shortened(self):
        payload = {
            "stellen": [
                {
                    "id": "2276",
                    "name": tracker.STATION_PREFIX
                    + "Innere Stadt - Verwaltungspolizei und innere Organisation",
                }
            ]
        }
        with mock.patch.object(tracker, "call_api", return_value=payload):
            self.assertEqual(
                tracker.find_stations(mock.Mock(), "appl", 6),
                [{"id": 2276, "name": "Innere Stadt"}],
            )


class ScanWindowTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(
                tracker, "open_session", return_value=(mock.Mock(), "appl")
            ),
            mock.patch.object(tracker, "find_topic_id", return_value=6),
            mock.patch.object(
                tracker,
                "find_stations",
                return_value=[{"id": 1, "name": "Brigittenau"}],
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_slots_inside_the_window_match(self):
        now = datetime.now(tracker.TIMEZONE)
        past = now - timedelta(days=1)
        soon = now + timedelta(days=1)
        later = now + timedelta(days=tracker.MAX_DAYS_AHEAD + 1)
        with mock.patch.object(
            tracker, "fetch_slots", return_value=[past, soon, later]
        ), redirect_stdout(io.StringIO()):
            result = tracker.scan(set())
        self.assertEqual(result["matches"]["Brigittenau"], [soon])
        self.assertEqual(result["earliest"]["Brigittenau"], past)


class LogLoadTest(unittest.TestCase):
    def test_reports_expected_checks(self):
        with mock.patch.object(tracker, "POLL_INTERVAL_SECONDS", 300), mock.patch.object(
            tracker, "POLL_DURATION_SECONDS", 3300
        ), redirect_stdout(io.StringIO()) as out:
            tracker.log_load(5)
        log = out.getvalue()
        self.assertIn("up to 11 check(s) per run", log)
        self.assertIn("~9 requests/scan", log)


if __name__ == "__main__":
    unittest.main()
