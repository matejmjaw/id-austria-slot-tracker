"""Offline unit tests for tracker.py.

These never touch the network or SMTP: every test either exercises a pure
function or replaces the portal/mail calls with fakes.
"""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tracker  # noqa: E402  (path setup must come first)


def make_result(matches: dict[str, list[datetime]]) -> dict:
    return {
        "matches": matches,
        "earliest": {station: min(slots) for station, slots in matches.items()},
        "failed": [],
        "now": datetime.now(tracker.TIMEZONE),
        "cutoff": datetime.now(tracker.TIMEZONE) + timedelta(days=30),
        "stations": len(matches),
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

    def test_skips_entries_without_a_timestamp(self):
        self.assertEqual(self._fetch([{}, {"termin": None}, {"x": 1}]), [])

    def test_skips_unparsable_timestamps(self):
        with redirect_stdout(io.StringIO()) as out:
            slots = self._fetch([{"termin": "not-a-date"}])
        self.assertEqual(slots, [])
        self.assertIn("Unparsable", out.getvalue())

    def test_non_list_payload_is_treated_as_empty(self):
        self.assertEqual(self._fetch({"error": "nope"}), [])

    def test_warns_when_the_first_page_is_not_ascending(self):
        with redirect_stdout(io.StringIO()) as out:
            self._fetch(
                [
                    {"termin": "2027-05-01T09:00:00+02:00"},
                    {"termin": "2027-04-01T09:00:00+02:00"},
                ]
            )
        self.assertIn("not ascending", out.getvalue())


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
            tracker, "POLL_DURATION_SECONDS", 1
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
