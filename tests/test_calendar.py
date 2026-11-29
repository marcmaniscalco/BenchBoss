from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from bench_boss.calendar import (
    _FETCH_HEADERS,
    _FETCH_TIMEOUT_SECONDS,
    CalendarEvent,
    WebCalReader,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_ical(events: list[dict]) -> bytes:
    """Build a minimal iCal byte string from a list of event dicts."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for e in events:
        lines += ["BEGIN:VEVENT"]
        lines += [f"{k}:{v}" for k, v in e.items()]
        lines += ["END:VEVENT"]
    lines += ["END:VCALENDAR"]
    return "\r\n".join(lines).encode()


def dt_str(dt: datetime) -> str:
    """Format a datetime as iCal DTSTART/DTEND value with UTC timezone."""
    return dt.strftime("%Y%m%dT%H%M%SZ")


def future(days: int = 1) -> datetime:
    return datetime.now(tz=UTC) + timedelta(days=days)


def past(days: int = 1) -> datetime:
    return datetime.now(tz=UTC) - timedelta(days=days)


# ---------------------------------------------------------------------------
# CalendarEvent
# ---------------------------------------------------------------------------


class TestCalendarEvent:
    def test_is_all_day_with_date(self):
        event = CalendarEvent(
            summary="All day",
            start=date(2026, 3, 22),
            end=None,
            location=None,
            description=None,
        )
        assert event.is_all_day() is True

    def test_is_not_all_day_with_datetime(self):
        event = CalendarEvent(
            summary="Timed",
            start=datetime(2026, 3, 22, 9, 0, tzinfo=UTC),
            end=None,
            location=None,
            description=None,
        )
        assert event.is_all_day() is False


# ---------------------------------------------------------------------------
# WebCalReader._normalize_url
# ---------------------------------------------------------------------------


class TestNormalizeUrl:
    def test_webcal_converted_to_https(self):
        reader = WebCalReader("webcal://example.com/cal.ics")
        assert reader.url == "https://example.com/cal.ics"

    def test_webcal_case_insensitive(self):
        reader = WebCalReader("WEBCAL://example.com/cal.ics")
        assert reader.url == "https://example.com/cal.ics"

    def test_https_unchanged(self):
        reader = WebCalReader("https://example.com/cal.ics")
        assert reader.url == "https://example.com/cal.ics"

    def test_http_unchanged(self):
        reader = WebCalReader("http://example.com/cal.ics")
        assert reader.url == "http://example.com/cal.ics"


# ---------------------------------------------------------------------------
# WebCalReader._parse
# ---------------------------------------------------------------------------


class TestParse:
    def test_parses_summary(self):
        raw = make_ical([{"SUMMARY": "Team Standup", "DTSTART": dt_str(future(1))}])
        events = WebCalReader._parse(raw)
        assert events[0].summary == "Team Standup"

    def test_parses_location(self):
        raw = make_ical(
            [{"SUMMARY": "Meeting", "DTSTART": dt_str(future(1)), "LOCATION": "Room 1"}]
        )
        events = WebCalReader._parse(raw)
        assert events[0].location == "Room 1"

    def test_parses_description(self):
        event_data = {
            "SUMMARY": "Event",
            "DTSTART": dt_str(future(1)),
            "DESCRIPTION": "Details here",
        }
        raw = make_ical([event_data])
        events = WebCalReader._parse(raw)
        assert events[0].description == "Details here"

    def test_empty_location_is_none(self):
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        events = WebCalReader._parse(raw)
        assert events[0].location is None

    def test_empty_description_is_none(self):
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        events = WebCalReader._parse(raw)
        assert events[0].description is None

    def test_parses_multiple_events(self):
        raw = make_ical(
            [
                {"SUMMARY": "Event A", "DTSTART": dt_str(future(1))},
                {"SUMMARY": "Event B", "DTSTART": dt_str(future(2))},
            ]
        )
        events = WebCalReader._parse(raw)
        assert len(events) == 2

    def test_empty_calendar_returns_empty_list(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR"
        events = WebCalReader._parse(raw)
        assert events == []


# ---------------------------------------------------------------------------
# WebCalReader.get_events (mocked HTTP)
# ---------------------------------------------------------------------------


class TestGetEvents:
    def _mock_reader(self, ical_bytes: bytes) -> WebCalReader:
        mock_response = MagicMock()
        mock_response.content = ical_bytes
        with patch("bench_boss.calendar.requests.get", return_value=mock_response):
            reader = WebCalReader("https://example.com/cal.ics")
            reader._fetch = lambda: ical_bytes
        return reader

    def test_returns_all_events(self):
        raw = make_ical(
            [
                {"SUMMARY": "Event A", "DTSTART": dt_str(future(1))},
                {"SUMMARY": "Event B", "DTSTART": dt_str(future(2))},
            ]
        )
        reader = self._mock_reader(raw)
        assert len(reader.get_events()) == 2

    def test_fetch_retries_http_error_without_response(self):
        """An HTTPError with no `.response` attached (not the usual shape
        from `raise_for_status()`, but possible from other requests
        internals) is treated as retryable by default, then re-raised
        once retries run out."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "404"
        )
        with (
            patch(
                "bench_boss.calendar.requests.get", return_value=mock_response
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            with pytest.raises(requests.exceptions.HTTPError, match="404"):
                reader.get_events()
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()


# ---------------------------------------------------------------------------
# WebCalReader._fetch (retry on empty body)
# ---------------------------------------------------------------------------


class TestFetch:
    def _mock_response(self, content: bytes) -> MagicMock:
        mock_response = MagicMock()
        mock_response.content = content
        return mock_response

    def test_returns_content_on_first_success(self):
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        with (
            patch(
                "bench_boss.calendar.requests.get",
                return_value=self._mock_response(raw),
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            assert reader._fetch() == raw
        mock_get.assert_called_once()
        mock_sleep.assert_not_called()

    def test_sends_browser_like_headers(self):
        """Some hosts (e.g. hna.com) 403 requests with no User-Agent, even
        though the same URL loads fine in a real browser."""
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        with patch(
            "bench_boss.calendar.requests.get",
            return_value=self._mock_response(raw),
        ) as mock_get:
            reader = WebCalReader("https://example.com/cal.ics")
            reader._fetch()
        mock_get.assert_called_once_with(
            "https://example.com/cal.ics",
            timeout=_FETCH_TIMEOUT_SECONDS,
            headers=_FETCH_HEADERS,
        )

    def test_retries_on_empty_body_then_succeeds(self):
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        responses = [self._mock_response(b""), self._mock_response(raw)]
        with (
            patch(
                "bench_boss.calendar.requests.get", side_effect=responses
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            assert reader._fetch() == raw
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()

    def test_raises_after_all_attempts_return_empty_body(self):
        with (
            patch(
                "bench_boss.calendar.requests.get",
                return_value=self._mock_response(b""),
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            with pytest.raises(ValueError, match="empty body"):
                reader._fetch()
        assert mock_get.call_count == 2
        assert mock_sleep.call_count == 1

    def test_retries_on_connection_error_then_succeeds(self):
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        with (
            patch(
                "bench_boss.calendar.requests.get",
                side_effect=[
                    requests.exceptions.ConnectionError("boom"),
                    self._mock_response(raw),
                ],
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            assert reader._fetch() == raw
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()

    def test_raises_last_error_after_all_attempts_raise(self):
        with (
            patch(
                "bench_boss.calendar.requests.get",
                side_effect=requests.exceptions.Timeout("timed out"),
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            with pytest.raises(requests.exceptions.Timeout, match="timed out"):
                reader._fetch()
        assert mock_get.call_count == 2
        assert mock_sleep.call_count == 1

    def test_http_error_from_raise_for_status_is_retried(self):
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        error_response = MagicMock()
        error_response.status_code = 503
        error_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "503", response=error_response
        )
        with (
            patch(
                "bench_boss.calendar.requests.get",
                side_effect=[error_response, self._mock_response(raw)],
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            assert reader._fetch() == raw
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()

    def test_http_4xx_error_is_not_retried(self):
        """A 4xx is a permanent client error (bad URL, auth, etc.) that a
        retry can't fix, so it should raise immediately."""
        error_response = MagicMock()
        error_response.status_code = 404
        error_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "404", response=error_response
        )
        with (
            patch(
                "bench_boss.calendar.requests.get", return_value=error_response
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            with pytest.raises(requests.exceptions.HTTPError, match="404"):
                reader._fetch()
        mock_get.assert_called_once()
        mock_sleep.assert_not_called()

    def test_http_429_is_retried(self):
        """429 Too Many Requests is a 4xx but transient — a retry can
        succeed once the rate limit clears."""
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        error_response = MagicMock()
        error_response.status_code = 429
        error_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "429", response=error_response
        )
        with (
            patch(
                "bench_boss.calendar.requests.get",
                side_effect=[error_response, self._mock_response(raw)],
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            assert reader._fetch() == raw
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()

    def test_http_408_is_retried(self):
        """408 Request Timeout is a 4xx but transient, same as 429."""
        raw = make_ical([{"SUMMARY": "Event", "DTSTART": dt_str(future(1))}])
        error_response = MagicMock()
        error_response.status_code = 408
        error_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "408", response=error_response
        )
        with (
            patch(
                "bench_boss.calendar.requests.get",
                side_effect=[error_response, self._mock_response(raw)],
            ) as mock_get,
            patch("bench_boss.calendar.time.sleep") as mock_sleep,
        ):
            reader = WebCalReader("https://example.com/cal.ics")
            assert reader._fetch() == raw
        assert mock_get.call_count == 2
        mock_sleep.assert_called_once()


# ---------------------------------------------------------------------------
# WebCalReader.get_upcoming
# ---------------------------------------------------------------------------


class TestGetUpcoming:
    def _reader_with_events(self, events: list[dict]) -> WebCalReader:
        raw = make_ical(events)
        reader = WebCalReader("https://example.com/cal.ics")
        reader._fetch = lambda: raw
        return reader

    def test_returns_events_within_window(self):
        reader = self._reader_with_events(
            [
                {"SUMMARY": "Soon", "DTSTART": dt_str(future(2))},
            ]
        )
        assert len(reader.get_upcoming(days=7)) == 1

    def test_excludes_past_events(self):
        reader = self._reader_with_events(
            [
                {"SUMMARY": "Past", "DTSTART": dt_str(past(1))},
            ]
        )
        assert reader.get_upcoming(days=7) == []

    def test_excludes_events_beyond_window(self):
        reader = self._reader_with_events(
            [
                {"SUMMARY": "Far future", "DTSTART": dt_str(future(30))},
            ]
        )
        assert reader.get_upcoming(days=7) == []

    def test_results_sorted_by_start(self):
        reader = self._reader_with_events(
            [
                {"SUMMARY": "Later", "DTSTART": dt_str(future(3))},
                {"SUMMARY": "Sooner", "DTSTART": dt_str(future(1))},
            ]
        )
        events = reader.get_upcoming(days=7)
        assert events[0].summary == "Sooner"
        assert events[1].summary == "Later"

    def test_empty_calendar_returns_empty_list(self):
        reader = self._reader_with_events([])
        assert reader.get_upcoming(days=7) == []


# ---------------------------------------------------------------------------
# WebCalReader.get_remaining
# ---------------------------------------------------------------------------


class TestGetRemaining:
    def _reader_with_events(self, events: list[dict]) -> WebCalReader:
        raw = make_ical(events)
        reader = WebCalReader("https://example.com/cal.ics")
        reader._fetch = lambda: raw
        return reader

    def test_returns_future_events(self):
        reader = self._reader_with_events(
            [{"SUMMARY": "Future", "DTSTART": dt_str(future(10))}]
        )
        assert len(reader.get_remaining()) == 1

    def test_excludes_past_events(self):
        reader = self._reader_with_events(
            [{"SUMMARY": "Past", "DTSTART": dt_str(past(1))}]
        )
        assert reader.get_remaining() == []

    def test_includes_events_beyond_7_day_window(self):
        reader = self._reader_with_events(
            [{"SUMMARY": "Far future", "DTSTART": dt_str(future(30))}]
        )
        assert len(reader.get_remaining()) == 1

    def test_results_sorted_by_start(self):
        reader = self._reader_with_events(
            [
                {"SUMMARY": "Later", "DTSTART": dt_str(future(5))},
                {"SUMMARY": "Sooner", "DTSTART": dt_str(future(1))},
            ]
        )
        events = reader.get_remaining()
        assert events[0].summary == "Sooner"
        assert events[1].summary == "Later"

    def test_empty_calendar_returns_empty_list(self):
        reader = self._reader_with_events([])
        assert reader.get_remaining() == []
