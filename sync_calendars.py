import os
import copy
import hashlib
import time
import json
import secrets
import tempfile
import requests
import config_io
import detail_levels
import icalendar
import configparser
import logging
from logging.handlers import RotatingFileHandler
from collections import namedtuple
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlparse, urlunparse, quote, unquote
import re
import string
from pytz import UTC, all_timezones, timezone


# Module-level logger so decorators (e.g. measure_time) and helpers can log
# even before setup_logging() has been called or when this module is imported
# by Streamlit (no __main__ block run).
logger = logging.getLogger(__name__)


def setup_logging(config):
    """Set up logging with rotation based on configuration."""
    # Get log level from config, default to INFO
    log_level = config.get('settings', 'log_level', fallback='INFO').upper()
    
    # Validate log level
    valid_log_levels = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
    if log_level not in valid_log_levels:
        raise ValueError(f"Invalid log_level specified in config.ini: {log_level}. Must be one of {', '.join(valid_log_levels)}")

    # Get log output and file settings
    default = 'icalsynchub.log'
    log_output = config.get('settings', 'log_output', fallback='both').lower()
    log_file = config.get('settings', 'log_file', fallback=default)
    if not log_file.strip(): log_file=default
    max_log_file_size = int(config.get('settings', 'max_log_file_size', fallback=10)) * 1024 * 1024  # MB to bytes
    log_backup_count = int(config.get('settings', 'log_backup_count', fallback=5))

    # Configure logger
    logger = logging.getLogger(__name__)
    logger.setLevel(getattr(logging, log_level))

    # Create handlers based on log_output
    handlers = []

    if log_output in ('file', 'both') and log_file:
        if os.path.isdir(log_file):
            raise ValueError(f"The log_file setting points to a directory, not a file: {log_file}")
        file_handler = RotatingFileHandler(log_file, maxBytes=max_log_file_size, backupCount=log_backup_count)
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        handlers.append(file_handler)

    if log_output in ('console', 'both'):
        console_handler = logging.StreamHandler()
        console_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        console_handler.setFormatter(console_formatter)
        handlers.append(console_handler)

    # No logging (disable all handlers)
    if log_output == 'none':
        logger.disabled = True
        return logger

    # Add handlers to logger
    for handler in handlers:
        logger.addHandler(handler)

    logger.info(f"Logging initialized with level {log_level}.")
    return logger


def measure_time(log_level='DEBUG'):
    """
    Decorator factory to measure and log the execution time of a function.

    Args:
        log_level (str): Logging level for the message ('INFO' or 'DEBUG').
    """
    def decorator(func):
        def wrapper(*args, **kwargs):
            start_time = time.time()
            result = func(*args, **kwargs)
            elapsed_time = time.time() - start_time
            log_message = f"{func.__name__} took {elapsed_time:.3f} seconds."
            
            # Log with the specified level
            if log_level.upper() == 'INFO':
                logger.info(log_message)
            else:
                logger.debug(log_message)
            
            return result
        return wrapper
    return decorator


def load_config(config_path):
    """Load configuration from a file."""
    return config_io.load_config(config_path)


def generate_random_filename():
    """Generate an unguessable filename for the iCal file.

    The name is the only secret protecting the file, so it comes from the
    secrets module, not random, whose output can be predicted.
    """
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(64)) + '.ics'


def resolve_output_filename(config, config_path, key='filename'):
    """Ensure the filename stored under `key` is defined and saved to the configuration."""
    output_path = config.get('settings', 'output_path', fallback='./')
    filename = config.get('settings', key, fallback=None)

    # Generate a random filename if not already defined
    if not filename:
        filename = generate_random_filename()
        config.set('settings', key, filename)
        # Persist only this key so the comments in config.ini survive.
        config_io.set_values(config_path, 'settings', {key: filename})

    return os.path.join(output_path, filename)


def load_urls(file_path):
    """Load valid calendar URLs and optional per-URL custom summaries from a file."""
    entries = []
    try:
        with open(file_path, 'r') as f:
            for line in f:
                line = line.rstrip('\n')
                if not line or line.strip().startswith('#'):
                    continue

                custom_summary = None
                url = line

                # If there's a fragment (allow optional space before '#'), treat the fragment as the custom summary
                if '#' in line:
                    base_url, fragment = line.split('#', 1)
                    base_url = base_url.strip()
                    fragment = fragment.strip()

                    # Treat whole fragment as the custom summary; empty fragment -> default 'Busy'
                    custom_summary = unquote(fragment) if fragment else 'Busy'

                    # Use the base URL (without the fragment) for fetching
                    url = base_url

                if custom_summary:
                    logger.debug(f"Loaded URL '{url}' with custom summary: '{custom_summary}'")
                entries.append((url, custom_summary))
        return entries
    except FileNotFoundError:
        logger.critical(f"URL file '{file_path}' not found.")
        logger.critical("Sync aborted, exiting!")
        exit(1)
        return []


def sanitize_url(url):
    """Sanitize URL to ensure proper encoding."""
    parsed_url = urlparse(url)
    # Decode any already-encoded path
    decoded_path = unquote(parsed_url.path)
    # Re-encode the path to ensure proper encoding
    sanitized_path = quote(decoded_path)
    return urlunparse((parsed_url.scheme, parsed_url.netloc, sanitized_path, parsed_url.params, parsed_url.query, parsed_url.fragment))


def _current_umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask


def write_file_atomic(path, text, mode=None):
    """Replace `path` with `text` so a reader sees the old file or the new one, never half of it.

    The text goes to a temporary file in the same directory (so the final
    rename stays on one filesystem) and is moved over `path` with os.replace().
    Writing straight into the served file would let a web server hand a
    calendar app a truncated calendar while the write is still in progress.

    The file keeps the mode of the one it replaces. A new file gets the mode
    open() would have given it; mkstemp() would otherwise leave 0600, which a
    web server running as another user could not read.
    """
    target = os.path.realpath(path)  # write through a symlink instead of replacing it
    fd, tmp_path = tempfile.mkstemp(
        dir=os.path.dirname(target), prefix=f".{os.path.basename(target)}.", suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        if mode is None:
            try:
                mode = os.stat(target).st_mode & 0o7777
            except FileNotFoundError:
                mode = 0o666 & ~_current_umask()
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


# How long a cached copy may stand in for a source that cannot be fetched.
# 0 means no limit.
DEFAULT_MAX_STALE_HOURS = 168


def source_cache_path(url):
    """Where the last good copy of `url` is kept.

    The file is named after a hash of the URL: calendar URLs often embed a
    secret key, which must not end up in a directory listing.
    """
    return os.path.join(SOURCE_CACHE_DIR, f"{hashlib.sha256(url.encode('utf-8')).hexdigest()}.ics")


def write_source_cache(url, calendar_data):
    """Keep `calendar_data`, a payload that just parsed cleanly, as the fallback for `url`.

    Best effort: a cache that cannot be written must never fail the sync. The
    copy holds full event details, so it is private to the sync's user.
    """
    try:
        os.makedirs(SOURCE_CACHE_DIR, mode=0o700, exist_ok=True)
        write_file_atomic(source_cache_path(url), calendar_data, mode=0o600)
    except OSError as e:
        logger.warning(f"Could not cache a calendar source: {e}")


def read_source_cache(url, max_stale_hours=DEFAULT_MAX_STALE_HOURS):
    """Return (calendar_data, cached_at) for the last good copy of `url`, or None.

    None also covers a copy older than `max_stale_hours`, so that a source that
    was deleted for good does not keep its events alive indefinitely.
    """
    path = source_cache_path(url)
    try:
        cached_at = datetime.fromtimestamp(os.stat(path).st_mtime)
        with open(path, 'r', encoding='utf-8', newline='') as f:
            calendar_data = f.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        logger.warning(f"Could not read a cached calendar source: {e}")
        return None
    if max_stale_hours > 0 and datetime.now() - cached_at > timedelta(hours=max_stale_hours):
        logger.warning(
            f"The cached copy from {cached_at:%Y-%m-%d %H:%M:%S} is older than "
            f"max_stale_hours ({max_stale_hours}); not using it.")
        return None
    return calendar_data, cached_at


def prune_source_cache(urls):
    """Delete cached copies of sources that are no longer listed.

    Each copy holds private event data, and nothing else would ever remove it.
    """
    keep = {os.path.basename(source_cache_path(url)) for url in urls}
    try:
        names = os.listdir(SOURCE_CACHE_DIR)
    except FileNotFoundError:
        return
    for name in names:
        # '.tmp' files are leftovers of a write that was interrupted.
        if (name.endswith('.ics') and name not in keep) or name.endswith('.tmp'):
            try:
                os.remove(os.path.join(SOURCE_CACHE_DIR, name))
                logger.info("Removed the cached copy of a source that is no longer listed.")
            except OSError as e:
                logger.warning(f"Could not remove cached calendar {name}: {e}")


def parse_calendar(calendar_data):
    """Parse an ICS payload, raising ValueError for anything that is not a calendar."""
    calendar = icalendar.Calendar.from_ical(calendar_data)
    if calendar.name != 'VCALENDAR':
        raise ValueError("not an iCalendar document")
    return calendar


@measure_time(log_level='DEBUG')
def fetch_calendar(url, retries, delay, timeout):
    """Fetch an iCal calendar from a URL with retries and timeout."""
    sanitized_url = sanitize_url(url)
    for attempt in range(retries):
        try:
            response = requests.get(sanitized_url, timeout=timeout)
            response.raise_for_status()
            # Without a declared charset, requests decodes any text/* body as
            # ISO-8859-1, which garbles UTF-8 calendars. RFC 5545 makes UTF-8
            # the default, so use it unless the server says otherwise.
            if 'charset' not in response.headers.get('Content-Type', '').lower():
                response.encoding = 'utf-8'
            return response.text
        except requests.RequestException as e:
            logger.warning(f"Error fetching calendar from {sanitized_url} (Attempt {attempt + 1}/{retries}): {e}")
            if attempt < retries - 1:
                time.sleep(delay)
    logger.error(f"Failed to fetch calendar from {sanitized_url} after {retries} attempts.")
    return None


def normalize_event_timezone(event):
    """Normalize time zones in VEVENT components."""
    for time_key in ['DTSTART', 'DTEND', 'RECURRENCE-ID']:
        if time_key in event:
            tzid = event[time_key].params.get('TZID')
            try:
                if tzid and tzid in all_timezones:
                    event[time_key].dt = event[time_key].dt.replace(tzinfo=timezone(tzid))
            except Exception as e:
                logger.warning(f"Error normalizing timezone for {time_key}: {e}")


def detect_event_timezone_issue(event, source_url, known_tzids):
    """Inspect a VEVENT and return a dict describing a TZ issue, or None.

    Issues detected:
      - 'floating': DTSTART/DTEND is a naive datetime (no TZID, no Z suffix).
        These render at a different wall-clock time depending on the viewer's
        local timezone, which is almost never what the author intended.
      - 'unknown_tzid': DTSTART/DTEND references a TZID that is neither part
        of the IANA database nor declared via VTIMEZONE in the source file.
        Most clients fall back to floating time silently.
    """
    for time_key in ('DTSTART', 'DTEND'):
        if time_key not in event:
            continue
        prop = event[time_key]
        tzid = prop.params.get('TZID')
        dt = prop.dt
        # All-day events use plain dates and are timezone-agnostic; skip them.
        if not isinstance(dt, datetime):
            continue
        if tzid:
            tzid_str = str(tzid)
            if tzid_str not in all_timezones and tzid_str not in known_tzids:
                return {
                    'type': 'unknown_tzid',
                    'time_key': time_key,
                    'tzid': tzid_str,
                    'uid': str(event.get('UID', '')),
                    'summary': str(event.get('SUMMARY', '')),
                    'source_url': source_url,
                }
        else:
            if dt.tzinfo is None:
                return {
                    'type': 'floating',
                    'time_key': time_key,
                    'tzid': None,
                    'uid': str(event.get('UID', '')),
                    'summary': str(event.get('SUMMARY', '')),
                    'source_url': source_url,
                }
    return None


def extract_timezones(calendar):
    """Extract and return VTIMEZONE components from a calendar."""
    timezones = []
    for component in calendar.walk():
        if component.name == "VTIMEZONE":
            timezones.append(component)
    return timezones


def add_timezones_to_calendar(target_calendar, timezones):
    """Add VTIMEZONE components to the target calendar, skipping duplicates."""
    existing_tzids = set()
    for component in target_calendar.walk():
        if component.name == "VTIMEZONE":
            existing_tzids.add(str(component.get('TZID')))
    for tz in timezones:
        tzid = str(tz.get('TZID'))
        if tzid not in existing_tzids:
            target_calendar.add_component(tz)
            existing_tzids.add(tzid)


def get_availability_label(event):
    """Return 'Free' if the event is transparent (free), otherwise 'Busy'."""
    transp = str(event.get('TRANSP', 'OPAQUE')).upper()
    return 'Free' if transp == 'TRANSPARENT' else 'Busy'


# The only VEVENT properties that survive below full detail. This is a whitelist
# on purpose: calendar servers add many fields that carry the event's content
# (X-ALT-DESC, URL, ATTACH, CATEGORIES, conference links in X-GOOGLE-* and
# X-MICROSOFT-*, ...) and a blocklist would leak whichever one it forgot.
SAFE_EVENT_PROPERTIES = frozenset({
    'UID', 'DTSTAMP', 'CREATED', 'LAST-MODIFIED', 'SEQUENCE',
    'DTSTART', 'DTEND', 'DURATION', 'RRULE', 'RDATE', 'EXDATE', 'RECURRENCE-ID',
    'SUMMARY', 'STATUS', 'TRANSP', 'CLASS',
    'COLOR', 'X-COLOR',
    'X-MICROSOFT-CDO-BUSYSTATUS', 'X-MICROSOFT-CDO-ALLDAYEVENT',
})


def strip_event_details(event):
    """Remove everything from a VEVENT except SAFE_EVENT_PROPERTIES.

    Sub-components go too: a VALARM carries its own DESCRIPTION, which is
    usually the event title.
    """
    for prop in list(event.keys()):
        if prop.upper() not in SAFE_EVENT_PROPERTIES:
            del event[prop]
    event.subcomponents = []


def derive_title_companion(main_path):
    """Write the title-level companion from an already-written main file.

    Only valid while the main file holds level ``all``: its events already
    carry the per-URL label, so stripping them gives exactly what a sync would
    render for ``title``. This lets the token page serve a user who was just
    switched to "Title only" without waiting for the next sync.

    Returns the companion's path.
    """
    dest = detail_levels.companion_path(main_path, detail_levels.TITLE)
    with open(main_path, 'rb') as f:
        calendar = icalendar.Calendar.from_ical(f.read())
    for event in calendar.walk('VEVENT'):
        strip_event_details(event)
    save_calendar(calendar, dest)  # atomic, so a reader never sees a half-written file
    return dest


def anonymize_event(event, summary="Busy"):
    """Reduce an event to availability only.

    Args:
        event: The VEVENT to anonymize
        summary: The text to use for the SUMMARY property when anonymized
    """
    if 'SUMMARY' in event:
        del event['SUMMARY']
    event.add('SUMMARY', summary)  # Replace with generic or custom text
    strip_event_details(event)


def get_event_date(event):
    """Extract the start date from an event, handling various formats."""
    if 'DTSTART' not in event:
        return None
    
    dt = event['DTSTART'].dt
    
    # Handle date-only events (convert to datetime).
    # All-day events represent the entire day, so use end-of-day (23:59:59)
    # to stay consistent with get_rrule_until() and avoid off-by-one filtering.
    if isinstance(dt, datetime):
        event_dt = dt
    else:
        from datetime import date
        if isinstance(dt, date):
            event_dt = datetime.combine(dt, datetime.max.time())
        else:
            return None
    
    # Convert to UTC if it has timezone info, otherwise assume UTC
    if event_dt.tzinfo is None:
        event_dt = event_dt.replace(tzinfo=UTC)
    else:
        event_dt = event_dt.astimezone(UTC)
    
    return event_dt


def is_recurring_event(event):
    """Check if an event is recurring (has RRULE or RDATE)."""
    return 'RRULE' in event or 'RDATE' in event


def get_rrule_until(event):
    """Extract the UNTIL date from an RRULE, if present. Returns a UTC datetime or None."""
    if 'RRULE' not in event:
        return None
    rrule = event['RRULE']
    until_list = rrule.get('UNTIL')
    if not until_list:
        return None
    until = until_list[0] if isinstance(until_list, list) else until_list
    from datetime import date
    if isinstance(until, datetime):
        if until.tzinfo is None:
            return until.replace(tzinfo=UTC)
        return until.astimezone(UTC)
    elif isinstance(until, date):
        return datetime.combine(until, datetime.max.time()).replace(tzinfo=UTC)
    return None


def should_include_event(event, start_date, end_date):
    """
    Determine if an event should be included based on the date range.
    
    Args:
        event: The calendar event to check
        start_date: Earliest date to include (datetime with timezone)
        end_date: Latest date to include (datetime with timezone)
    
    Returns:
        bool: True if the event should be included, False otherwise
    """
    # Recurring events should always be included unless they have definitively ended
    if is_recurring_event(event):
        until = get_rrule_until(event)
        if until is not None and until < start_date:
            logger.debug("Recurring event excluded: RRULE UNTIL is before date range")
            return False
        logger.debug("Recurring event included")
        return True

    event_date = get_event_date(event)
    
    if event_date is None:
        # If we can't determine the date, include the event to be safe
        logger.debug("Event has no valid DTSTART, including by default")
        return True
    
    # Check if event is within the date range
    if start_date <= event_date <= end_date:
        return True
    
    # Check if DTEND exists and the event spans into our range
    if 'DTEND' in event:
        dt_end = event['DTEND'].dt
        if isinstance(dt_end, datetime):
            event_end = dt_end
        else:
            from datetime import date
            if isinstance(dt_end, date):
                event_end = datetime.combine(dt_end, datetime.max.time())
            else:
                return False
        
        if event_end.tzinfo is None:
            event_end = event_end.replace(tzinfo=UTC)
        else:
            event_end = event_end.astimezone(UTC)
        
        # Include if the event spans into our date range
        if event_date <= end_date and event_end >= start_date:
            return True
    
    return False


# One source's parsed contribution, kept independent of how it will be rendered:
# the events are date-filtered, timezone-corrected and conflict-checked, but no
# anonymization or per-URL labelling has been applied to them yet.
CollectedSource = namedtuple(
    'CollectedSource', ['url', 'custom_summary', 'timezones', 'events'])

# Everything a single round of fetching yields. Renderers turn this into ICS
# variants without touching the network again.
CollectedSources = namedtuple(
    'CollectedSources', ['sources', 'source_stats', 'tz_conflicts'])


@measure_time(log_level='DEBUG')
def collect_calendar_sources(calendar_entries, retries, delay, timeout, filter_by_date=False,
                             past_days=14, future_months=2, *, show_details=False,
                             max_stale_hours=DEFAULT_MAX_STALE_HOURS):
    """Fetch and parse every calendar source exactly once.

    This is the expensive half of a sync: it performs the HTTP requests, parses
    the ICS payloads, applies date filtering and the per-UID timezone overrides,
    and records timezone conflicts. The result can be rendered into any number
    of ICS variants by render_calendar() without refetching anything.

    A source that cannot be loaded -- the request fails, or the answer is not
    a calendar -- is served from the last copy that did load, so a short outage
    at the provider does not make its events vanish from every subscription.
    Such a source is reported with status ``stale`` (and counts as failed on
    the health dashboard); one with no usable copy is reported as ``error`` and
    contributes no events.

    Args:
        calendar_entries: Iterable of (url, custom_summary) tuples where custom_summary may be None.
        show_details: The global detail level (or a bool, see detail_levels).
            Affects only the SUMMARY stored on timezone conflict records, so
            that admin diagnostics carry no real event titles while the level
            is ``none``. The collected events themselves are never anonymized
            here -- that is render_calendar()'s job.
            Keyword-only and defaulting to False so that omitting it degrades
            the conflict log rather than leaking event titles into it.
        max_stale_hours: How old a cached copy may be and still stand in for a
            failing source; 0 means no limit.

    Note:
        Date filtering happens at this stage because every variant currently
        shares one window. A per-variant window would instead belong in
        render_calendar(), with this stage collecting the widest range needed.
        The cache stores the payload as fetched and the window is applied again
        when it is used, so a cached copy is filtered against the current date.

    Returns:
        CollectedSources: the per-source events, plus source_stats and
        tz_conflicts describing this round of fetching.
    """
    # Calculate date range if filtering is enabled
    start_date = None
    end_date = None
    if filter_by_date:
        now = datetime.now(UTC)
        start_date = now - timedelta(days=past_days)
        end_date = now + timedelta(days=future_months * 30)  # Approximate months as 30 days
        logger.info(f"Filtering events: from {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}")

    total_events = 0
    filtered_events = 0
    sources = []
    source_stats = []
    tz_conflicts = []
    tz_overrides = load_tz_overrides()
    titles_allowed = detail_levels.parse_level(show_details) != detail_levels.NONE

    def ingest(calendar_data, url, into):
        """Parse one payload into `into`, raising an exception if it is not usable.

        `into` is filled as it goes, so after a failure it holds whatever parsed
        cleanly before it.
        """
        calendar = parse_calendar(calendar_data)
        into.timezones = extract_timezones(calendar)
        # TZIDs declared via VTIMEZONE in this source – treated as known.
        source_tzids = {str(tz.get('TZID')) for tz in into.timezones}
        for component in calendar.walk():
            if component.name == "VEVENT":
                into.total += 1

                # Apply the override before filtering and conflict detection.
                # Otherwise the date filter treats floating times as UTC.
                uid = str(component.get('UID', ''))
                override = tz_overrides.get(uid)
                if override and override.get('tzid'):
                    apply_tz_override(component, override['tzid'])

                if filter_by_date and not should_include_event(component, start_date, end_date):
                    into.filtered += 1
                    continue

                issue = detect_event_timezone_issue(component, url, source_tzids)
                if issue is not None:
                    if not titles_allowed:
                        issue['summary'] = get_availability_label(component)
                    into.conflicts.append(issue)
                normalize_event_timezone(component)
                into.events.append(component)

    def new_ingest():
        return SimpleNamespace(timezones=[], events=[], conflicts=[], total=0, filtered=0)

    for url, custom_summary in calendar_entries:
        src_stat = {
            'url': url,
            'custom_summary': custom_summary,
            'status': 'error',
            'response_time': 0.0,
            'event_count': 0,
            'error': None,
            'cached_at': None,
        }
        fetch_start = time.time()
        calendar_data = fetch_calendar(url, retries, delay, timeout)
        src_stat['response_time'] = round(time.time() - fetch_start, 3)

        result = new_ingest()
        failure = None
        if calendar_data:
            try:
                ingest(calendar_data, url, result)
                # Only a payload that went through completely becomes the
                # fallback, so an HTML error page can never replace a good copy.
                write_source_cache(url, calendar_data)
            except Exception as e:
                # Feeds are untrusted input and malformed ones raise more than
                # ValueError (duplicate properties, out-of-range dates, ...).
                # One bad source must not stop the sync for all the others.
                logger.error(f"Error parsing calendar from {url}: {type(e).__name__}: {e}")
                failure = str(e) or type(e).__name__
        else:
            failure = 'Failed to fetch after all retries'

        if failure is None:
            src_stat['status'] = 'ok'
        else:
            src_stat['error'] = failure
            cached = read_source_cache(url, max_stale_hours)
            if cached is not None:
                cached_data, cached_at = cached
                fallback = new_ingest()
                try:
                    ingest(cached_data, url, fallback)
                except Exception as e:
                    logger.error(f"The cached copy of {url} is unusable: {type(e).__name__}: {e}")
                else:
                    result = fallback
                    src_stat['status'] = 'stale'
                    src_stat['cached_at'] = cached_at.isoformat(timespec='seconds')
                    logger.warning(
                        f"Using cached copy from {cached_at:%Y-%m-%d %H:%M:%S} for {url} ({failure}).")
            # With no usable copy, keep whatever parsed cleanly before the
            # failure; the source is still reported as failed so the health
            # dashboard flags it.
        if src_stat['status'] != 'error':
            src_stat['event_count'] = len(result.events)

        total_events += result.total
        filtered_events += result.filtered
        tz_conflicts.extend(result.conflicts)
        source_stats.append(src_stat)
        sources.append(CollectedSource(url, custom_summary, result.timezones, result.events))

    if filter_by_date:
        logger.info(f"Processed {total_events} events, filtered out {filtered_events}, kept {total_events - filtered_events}")
    if tz_conflicts:
        logger.info(f"Detected {len(tz_conflicts)} timezone issue(s) across all sources.")

    return CollectedSources(sources, source_stats, tz_conflicts)


@measure_time(log_level='DEBUG')
def render_calendar(collected, detail_level, use_custom_summary=True):
    """Build one merged ICS variant from an already-collected set of sources.

    Pure post-processing: no network access, and the collected events are left
    untouched, so the same CollectedSources can be rendered any number of times.

    Args:
        collected: A CollectedSources as returned by collect_calendar_sources().
        detail_level: ``none`` reduces every event to a Busy/Free label,
            ``title`` keeps the title but drops all other content, ``all`` keeps
            the complete event. A bool is accepted too (see detail_levels).
        use_custom_summary: When False, the per-URL custom summaries are ignored
            and every event keeps its original SUMMARY.
    """
    detail_level = detail_levels.parse_level(detail_level)
    combined_calendar = icalendar.Calendar()
    combined_calendar.add('prodid', '-//ramhee98//iCalSyncHub//EN')
    combined_calendar.add('version', '2.0')
    combined_calendar.add('calscale', 'GREGORIAN')
    combined_calendar.add('method', 'PUBLISH')

    for source in collected.sources:
        add_timezones_to_calendar(combined_calendar, copy.deepcopy(source.timezones))
        label = f" [{source.custom_summary}]" if (source.custom_summary and use_custom_summary) else ""
        for event in source.events:
            # Copy before mutating: anonymize_event() and the label rewrite edit
            # the component in place, which would otherwise corrupt the shared
            # collection for every later render.
            component = copy.deepcopy(event)
            if detail_level == detail_levels.NONE:
                status = get_availability_label(component)
                anonymize_event(component, f"{status}{label}")
            else:
                if label:
                    existing = str(component.get('SUMMARY', ''))
                    if 'SUMMARY' in component:
                        del component['SUMMARY']
                    component.add('SUMMARY', f"{existing}{label}")
                if detail_level == detail_levels.TITLE:
                    strip_event_details(component)
            combined_calendar.add_component(component)

    return combined_calendar


def merge_calendars(calendar_entries, retries, delay, timeout, show_details, filter_by_date=False,
                    past_days=14, future_months=2, use_custom_summary=True):
    """Fetch every source and render a single merged calendar.

    Convenience wrapper for callers that need exactly one variant. Producing
    several variants should instead call collect_calendar_sources() once and
    render_calendar() per variant, so each source is fetched only a single time.

    Args:
        calendar_entries: Iterable of (url, custom_summary) tuples where custom_summary may be None.
        use_custom_summary: When False, the per-URL custom summaries are ignored and every
            event keeps its original SUMMARY.
    """
    collected = collect_calendar_sources(
        calendar_entries, retries, delay, timeout,
        filter_by_date, past_days, future_months, show_details=show_details,
    )
    calendar = render_calendar(collected, show_details, use_custom_summary)
    return calendar, collected.source_stats, collected.tz_conflicts


@measure_time(log_level='DEBUG')
def save_calendar(calendar, output_path):
    """Save the merged calendar to a file, replacing any previous version in one step."""
    # Serialize the calendar
    ical_output = calendar.to_ical().decode('utf-8')

    # Unfold continuation lines (CRLF + space/tab) so we can process full logical lines
    ical_output = re.sub(r'\r?\n[ \t]', '', ical_output)

    # Fix TZID quoting (only remove quotes around TZID values, not all quotes)
    ical_output = re.sub(r'TZID="([^"]*)"', r'TZID=\1', ical_output)

    # Split comma-separated EXDATE values into separate lines (Outlook compatibility)
    def split_exdates(match):
        prefix = match.group(1)  # e.g. "EXDATE;TZID=Europe/Zurich:"
        dates = match.group(2).split(',')
        return '\r\n'.join(f'{prefix}{d}' for d in dates)

    ical_output = re.sub(
        r'(EXDATE[^:]*:)([^\r\n]*,[^\r\n]*)',
        split_exdates,
        ical_output
    )

    # Re-fold lines longer than 75 octets per RFC 5545.
    # Slice on UTF-8 character boundaries so multi-byte characters
    # (emoji, accents, CJK) are never split mid-character.
    def _utf8_safe_slice(data: bytes, max_bytes: int) -> tuple[bytes, bytes]:
        if len(data) <= max_bytes:
            return data, b''
        cut = max_bytes
        # Walk back until we're at a UTF-8 lead byte (not a continuation byte 10xxxxxx).
        while cut > 0 and (data[cut] & 0xC0) == 0x80:
            cut -= 1
        return data[:cut], data[cut:]

    # Split on CRLF only: splitlines() also breaks on characters such as
    # U+2028 or U+0085, which may legitimately appear inside a value.
    lines = ical_output.rstrip('\r\n').split('\r\n')
    folded_lines = []
    for line in lines:
        encoded = line.encode('utf-8')
        if len(encoded) <= 75:
            folded_lines.append(line)
        else:
            first, remaining = _utf8_safe_slice(encoded, 75)
            folded_lines.append(first.decode('utf-8'))
            while remaining:
                chunk, remaining = _utf8_safe_slice(remaining, 74)
                folded_lines.append(' ' + chunk.decode('utf-8'))

    ical_output = '\r\n'.join(folded_lines) + '\r\n'

    # Save the corrected data
    write_file_atomic(output_path, ical_output)


@measure_time(log_level='DEBUG')
def validate_calendar(file_path):
    try:
        with open(file_path, 'r') as f:
            icalendar.Calendar.from_ical(f.read())
        logger.debug("Exported ICS file is valid.")
    except Exception as e:
        logger.error(f"Validation of exported ICS file failed: {e}")


def ensure_all_user_ics_symlinks(output_path, show_details):
    """Re-route every non-expired user ICS symlink so it points to the correct
    target (main file or the companion for a lower level) based on the current
    global detail level and each user's level.  Called after each sync so
    changes to config.ini or the Streamlit selector are automatically picked up
    without requiring a manual 'Ensure Links' action."""
    output_dir = os.path.dirname(output_path)
    main_target = output_path
    global_level = detail_levels.parse_level(show_details)
    tokens_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'user_tokens.txt')
    if not os.path.exists(tokens_file):
        return
    with open(tokens_file, 'r') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            # Format: username:token:expiration:level
            # The expiration contains colons (ISO 8601), so split to 3 parts
            # only, then peel the trailing level off the right.
            parts = line.split(':', 2)
            if len(parts) < 2:
                continue
            token = parts[1]
            expiration, user_level = detail_levels.split_token_rest(parts[2] if len(parts) > 2 else '')
            # Skip expired tokens. If the expiration value is unparseable we
            # treat the token as expired (fail-closed) and warn, rather than
            # silently routing the user as if they had a valid token.
            if expiration:
                try:
                    if datetime.now() > datetime.fromisoformat(expiration):
                        continue
                except Exception:
                    logger.warning(
                        f"Token '{token}' has unparseable expiration "
                        f"'{expiration}'; treating as expired."
                    )
                    continue
            # A user at the global level reads the main file; a lower level reads
            # that level's companion. A user can never exceed the global level.
            target = detail_levels.available_target(main_target, global_level, user_level)
            link_name = os.path.join(output_dir, f"{token}.ics")
            try:
                needs_update = False
                if os.path.islink(link_name):
                    if os.readlink(link_name) != target:
                        os.remove(link_name)
                        needs_update = True
                elif not os.path.exists(link_name):
                    needs_update = True
                if needs_update:
                    os.symlink(target, link_name)
                    logger.info(f"Re-routed ICS symlink for token '{token}' → {os.path.basename(target)}")
            except Exception as e:
                logger.warning(f"Failed to update ICS symlink for token '{token}': {e}")


def remove_stale_companions(output_path, raw_output_path, show_details):
    """Delete companion files that the current global level no longer writes.

    Without this, lowering the level would leave the old, more detailed file on
    disk (a ``_title`` file full of event titles after switching to ``none``).
    The next sync recreates a companion if the level is raised again.
    """
    for level in detail_levels.stale_companion_levels(show_details):
        path = detail_levels.companion_path(output_path, level)
        # Never touch a file that is also configured as the main or raw output
        if path in (output_path, raw_output_path) or not os.path.isfile(path):
            continue
        try:
            os.remove(path)
            logger.info(f"Removed stale {detail_levels.LABELS[level]} companion ICS: {os.path.basename(path)}")
        except OSError as e:
            logger.warning(f"Could not remove stale companion {os.path.basename(path)}: {e}")


SYNC_STATUS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sync_status.json')
TZ_OVERRIDES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tz_overrides.json')
SOURCE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache')
MAX_HISTORY_ENTRIES = 50


def load_tz_overrides():
    """Load per-UID timezone overrides written by the dashboard.

    File format: {"<uid>": {"tzid": "Europe/Zurich"}}  -- tzid="UTC" forces UTC.
    Missing file or invalid JSON yields an empty dict.
    """
    if not os.path.exists(TZ_OVERRIDES_FILE):
        return {}
    try:
        with open(TZ_OVERRIDES_FILE, 'r') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def apply_tz_override(event, tzid):
    """Apply a timezone override to an event's naive datetimes.

    Covers DTSTART/DTEND plus RECURRENCE-ID and EXDATE, so the exceptions of a
    recurring event keep matching the instances they refer to. All-day dates
    and already-aware datetimes are left alone.

    The properties are re-added rather than having their .dt swapped: the
    TZID parameter that ends up in the file is set when a property is built,
    so assigning an aware datetime to an existing property would still be
    serialized as floating time.
    """
    if tzid not in all_timezones:
        return False
    tz = timezone(tzid)
    changed = False
    for time_key in ('DTSTART', 'DTEND', 'RECURRENCE-ID'):
        if time_key not in event:
            continue
        dt = event[time_key].dt
        if isinstance(dt, datetime) and dt.tzinfo is None:
            del event[time_key]
            event.add(time_key, tz.localize(dt))
            changed = True
    if 'EXDATE' in event:
        exdates = event['EXDATE']
        if not isinstance(exdates, list):
            exdates = [exdates]
        dts = [entry.dt for exdate in exdates for entry in exdate.dts]
        if any(isinstance(dt, datetime) and dt.tzinfo is None for dt in dts):
            del event['EXDATE']
            for dt in dts:
                if isinstance(dt, datetime) and dt.tzinfo is None:
                    dt = tz.localize(dt)
                event.add('EXDATE', dt)
            changed = True
    return changed


def save_sync_status(source_stats, sync_duration, tz_conflicts=None):
    """Persist per-source fetch results and append to sync history."""
    # Load existing data to preserve history
    existing = {}
    if os.path.exists(SYNC_STATUS_FILE):
        try:
            with open(SYNC_STATUS_FILE, 'r') as f:
                existing = json.load(f)
        except (json.JSONDecodeError, OSError):
            existing = {}

    history = existing.get('history', [])

    sources_ok = sum(1 for s in source_stats if s['status'] == 'ok')
    sources_failed = sum(1 for s in source_stats if s['status'] != 'ok')
    total_events = sum(s['event_count'] for s in source_stats)

    now_iso = datetime.now().isoformat(timespec='seconds')

    history.append({
        'timestamp': now_iso,
        'duration': sync_duration,
        'total_events': total_events,
        'sources_ok': sources_ok,
        'sources_failed': sources_failed,
    })
    # Keep only the most recent entries
    history = history[-MAX_HISTORY_ENTRIES:]

    status = {
        'last_sync': now_iso,
        'sync_duration': sync_duration,
        'total_events': total_events,
        'sources': source_stats,
        'history': history,
        'tz_conflicts': tz_conflicts or [],
    }

    try:
        with open(SYNC_STATUS_FILE, 'w') as f:
            json.dump(status, f, indent=2)
    except OSError as e:
        logger.warning(f"Failed to write sync status file: {e}")


def sync_calendars(url_file_path, config, config_path, logger):
    """Sync calendars as per the configuration."""
    output_path = resolve_output_filename(config, config_path)
    raw_output_path = resolve_output_filename(config, config_path, 'filename_raw')
    sync_interval = int(config.get('settings', 'sync_interval'))
    retries = int(config.get('settings', 'retries', fallback=3))
    delay = int(config.get('settings', 'delay', fallback=5))
    timeout = int(config.get('settings', 'timeout', fallback=10))
    raw_show_details = config.get('settings', 'show_details', fallback='true')
    show_details = detail_levels.parse_level(raw_show_details)
    if not detail_levels.is_level(raw_show_details):
        logger.warning(
            f"show_details = '{raw_show_details}' is not one of none, title, all, true, false; "
            f"falling back to '{show_details}' so that no more than intended is published."
        )
    filter_by_date = config.getboolean('settings', 'filter_by_date', fallback=False)
    past_days = int(config.get('settings', 'past_days', fallback=14))
    future_months = int(config.get('settings', 'future_months', fallback=2))
    max_stale_hours = int(config.get('settings', 'max_stale_hours', fallback=DEFAULT_MAX_STALE_HOURS))

    logger.info(f"Output file: {os.path.basename(output_path)}")
    logger.info(f"Detail level: {show_details}")
    logger.info(f"Raw output file: {os.path.basename(raw_output_path)}")
    logger.info(f"Output directory: {os.path.dirname(output_path)}")
    
    if filter_by_date:
        logger.info(f"Date filtering enabled: past {past_days} days, future {future_months} months")

    def remove_expired_symlinks():
        tokens_file = os.path.join(os.path.dirname(__file__), 'user_tokens.txt')
        if not os.path.exists(tokens_file):
            return
        output_dir = os.path.dirname(output_path)
        with open(tokens_file, 'r') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                # Format: username:token:expiration:level
                # The expiration contains colons, so split to 3 parts then
                # peel the trailing level off the right.
                parts = line.split(':', 2)
                if len(parts) < 2:
                    continue
                token = parts[1]
                expiration, _ = detail_levels.split_token_rest(parts[2] if len(parts) > 2 else '')
                if expiration:
                    try:
                        exp_dt = datetime.fromisoformat(expiration)
                        if datetime.now() > exp_dt:
                            for ext in ('.ics', '.html'):
                                link = os.path.join(output_dir, f"{token}{ext}")
                                if os.path.islink(link) or os.path.exists(link):
                                    os.remove(link)
                                    logger.info(f"Removed expired token file: {link}")
                    except Exception:
                        continue

    while True:
        remove_expired_symlinks()
        logger.info(f"Starting sync at {datetime.now()}")
        start_time = time.time()
        files_written = True
        calendar_urls = load_urls(url_file_path)
        if not calendar_urls:
            logger.error("No valid calendar URLs found.")
            files_written = False
        else:
            # Fetch and parse every source once, then render each ICS variant
            # from that single collection -- rendering never hits the network.
            collected = collect_calendar_sources(
                calendar_urls, retries, delay, timeout,
                filter_by_date, past_days, future_months, show_details=show_details,
                max_stale_hours=max_stale_hours,
            )
            source_stats = collected.source_stats
            tz_conflicts = collected.tz_conflicts
            prune_source_cache([url for url, _ in calendar_urls])

            stale = sum(1 for s in source_stats if s['status'] == 'stale')
            if stale:
                logger.warning(f"{stale} of {len(source_stats)} source(s) are served from a cached copy.")
            # Rewriting the files from a collection in which nothing loaded would
            # publish an empty calendar, and calendar apps then drop their events.
            # Keep what is there; the health dashboard still records the failure.
            if not any(s['status'] in ('ok', 'stale') for s in source_stats):
                logger.error(
                    f"None of the {len(source_stats)} calendar source(s) could be loaded and none has a "
                    f"usable cached copy; leaving the existing ICS files untouched.")
                files_written = False
            else:
                files_written = True
                merged_calendar = render_calendar(collected, show_details)
                save_calendar(merged_calendar, output_path)
                validate_calendar(output_path)
                # Every level below the global one gets a companion file, so per-user
                # access can be limited without exposing more than that user may see.
                for level in detail_levels.companion_levels(show_details):
                    companion_path = detail_levels.companion_path(output_path, level)
                    save_calendar(render_calendar(collected, level), companion_path)
                    validate_calendar(companion_path)
                    logger.info(f"{detail_levels.LABELS[level]} companion ICS saved: {os.path.basename(companion_path)}")
                # Companion file that keeps each event's original SUMMARY, i.e. the
                # per-URL custom summaries from calendar_urls.txt are not applied.
                # Nothing references it yet; it just sits next to the main file.
                raw_calendar = render_calendar(collected, show_details, use_custom_summary=False)
                save_calendar(raw_calendar, raw_output_path)
                validate_calendar(raw_output_path)
                logger.info(f"Raw companion ICS saved: {os.path.basename(raw_output_path)}")
                # Re-route per-user ICS symlinks so any change to global or per-user
                # show_details is applied automatically on the next sync cycle.
                ensure_all_user_ics_symlinks(output_path, show_details)
                # Only now, with every link re-routed, drop companions the current
                # level no longer produces (e.g. a _title file after going to 'none').
                remove_stale_companions(output_path, raw_output_path, show_details)
            # Save sync status for the health dashboard
            sync_duration = round(time.time() - start_time, 3)
            save_sync_status(source_stats, sync_duration, tz_conflicts)
        elapsed = round(time.time() - start_time, 3)
        if files_written:
            logger.info(f"Sync completed in {elapsed} seconds.")
        else:
            logger.warning(f"Sync finished in {elapsed} seconds without updating any calendar file.")

        if sync_interval == 0:
            logger.info("Sync interval is 0. Ending after one sync.")
            break

        logger.info(f"Next sync in {sync_interval} seconds.")
        time.sleep(sync_interval)


if __name__ == "__main__":
    script_dir = os.path.dirname(os.path.abspath(__file__))
    CONFIG_PATH = os.path.join(script_dir, 'config.ini')
    URL_FILE_PATH = os.path.join(script_dir, 'calendar_urls.txt')

    if not os.path.exists(CONFIG_PATH):
        print(f"Configuration file '{CONFIG_PATH}' not found.")
        print("Sync aborted, exiting!")
        exit(1)

    config = load_config(CONFIG_PATH)
    logger = setup_logging(config)
    sync_calendars(URL_FILE_PATH, config, CONFIG_PATH, logger)