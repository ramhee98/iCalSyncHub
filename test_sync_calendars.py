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
