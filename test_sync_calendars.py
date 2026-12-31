import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import sync_calendars as sync


class DateFilterTests(unittest.TestCase):
    def test_timezone_overrides_apply_before_date_filtering(self):
        # The window starts now. Applying the offsets puts the earlier wall
        # time in the future (UTC-10) and the later one in the past (UTC+9).
        now = datetime.now(timezone.utc)
        earlier = now - timedelta(hours=3)
        later = now + timedelta(hours=3)
        calendar = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:honolulu\r\nDTSTAMP:20260101T000000Z\r\n"
            f"DTSTART:{earlier:%Y%m%dT%H%M%S}\r\n"
            "DURATION:PT30M\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:tokyo\r\nDTSTAMP:20260101T000000Z\r\n"
            f"DTSTART:{later:%Y%m%dT%H%M%S}\r\n"
            "DURATION:PT30M\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        overrides = {
            'honolulu': {'tzid': 'Pacific/Honolulu'},
            'tokyo': {'tzid': 'Asia/Tokyo'},
        }

        with patch.object(sync, 'fetch_calendar', return_value=calendar), \
             patch.object(sync, 'load_tz_overrides', return_value=overrides), \
             patch.object(sync, 'write_source_cache'):
            collected = sync.collect_calendar_sources(
                [('https://example.org/feed.ics', None)], retries=1, delay=0,
                timeout=1, filter_by_date=True, past_days=0,
            )

        events = collected.sources[0].events
        self.assertEqual([str(event['UID']) for event in events], ['honolulu'])
        self.assertEqual(collected.tz_conflicts, [])


def make_calendar(uid, *lines):
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN",
        "BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20260101T000000Z", *lines,
        "END:VEVENT", "END:VCALENDAR", "",
    ])


class MalformedSourceTests(unittest.TestCase):
    BAD_URL = 'https://example.org/bad.ics'
    GOOD_URL = 'https://example.org/good.ics'
    GOOD = make_calendar('good', 'DTSTART:20260115T090000Z')
    # Neither of these fails with a ValueError.
    DUPLICATE_START = make_calendar(
        'bad', 'DTSTART:20260115T090000Z', 'DTSTART:20260116T090000Z')
    OUT_OF_RANGE = make_calendar('bad', 'DTSTART:00010101T000000')

    def collect(self, bad_payload, cached=None):
        payloads = {self.BAD_URL: bad_payload, self.GOOD_URL: self.GOOD}
        cache_entry = None if cached is None else (cached, datetime.now())
        with patch.object(sync, 'fetch_calendar', side_effect=lambda url, *_: payloads[url]), \
             patch.object(sync, 'load_tz_overrides', return_value={'bad': {'tzid': 'Asia/Tokyo'}}), \
             patch.object(sync, 'read_source_cache', return_value=cache_entry), \
             patch.object(sync, 'write_source_cache') as write_cache:
            collected = sync.collect_calendar_sources(
                [(self.BAD_URL, None), (self.GOOD_URL, None)], retries=1, delay=0, timeout=1)
        # A malformed payload must never replace the last good copy.
        write_cache.assert_called_once_with(self.GOOD_URL, self.GOOD)
        statuses = [stat['status'] for stat in collected.source_stats]
        uids = [[str(event['UID']) for event in source.events] for source in collected.sources]
        return statuses, uids

    def test_malformed_source_does_not_stop_the_others(self):
        for name, payload in (('duplicate start', self.DUPLICATE_START),
                              ('out of range', self.OUT_OF_RANGE)):
            with self.subTest(name):
                self.assertEqual(self.collect(payload), (['error', 'ok'], [[], ['good']]))

    def test_malformed_source_falls_back_to_the_cached_copy(self):
        cached = make_calendar('cached', 'DTSTART:20260115T090000Z')
        self.assertEqual(self.collect(self.DUPLICATE_START, cached),
                         (['stale', 'ok'], [['cached'], ['good']]))

    def test_malformed_cached_copy_does_not_stop_the_others(self):
        self.assertEqual(self.collect(self.DUPLICATE_START, self.OUT_OF_RANGE),
                         (['error', 'ok'], [[], ['good']]))
