"""Turn web server access logs into per-user calendar access records.

iCalSyncHub never serves a request itself: the web server hands out
``<token>.ics`` and ``<token>.html`` as static files from the output directory.
The token in the requested file name identifies the user, so the web server's
access log already says who fetched what. This module reads that log (the
standard "combined" format that nginx and Apache both use by default) and maps
each calendar request back to a username via ``user_tokens.txt``.

Nothing here depends on Streamlit, so the parsing can be tested on its own.
"""
import glob
import gzip
import ipaddress
import json
import os
import re
import tempfile
from collections import namedtuple
from datetime import datetime
from urllib.parse import unquote, urlsplit

import detail_levels

# 1.2.3.4 - user [27/Nov/2026:10:00:00 +0100] "GET /x.ics HTTP/1.1" 200 512 "ref" "ua"
_COMBINED_RE = re.compile(
    r'^(?P<addr>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] '
    r'"(?P<method>[A-Z]+) (?P<target>\S+)[^"]*" (?P<status>\d{3}) \S+'
    r'(?: "(?P<referer>(?:[^"\\]|\\.)*)" "(?P<agent>(?:[^"\\]|\\.)*)")?'
)
_TIME_FORMAT = '%d/%b/%Y:%H:%M:%S %z'

# Tokens are generated as 64 alphanumeric characters. The lower bound is loose
# so hand-made tokens are still recognised, but high enough that ordinary
# pages such as /index.html are never mistaken for one.
_TOKEN_FILE_RE = re.compile(r'^(?P<token>[A-Za-z0-9_-]{16,})\.(?P<ext>ics|html)$')

KIND_SUBSCRIPTION = 'subscription'  # a calendar app polling <token>.ics
KIND_VIEWER_PAGE = 'viewer page'    # someone opening <token>.html
KIND_VIEWER_DATA = 'viewer data'    # the viewer page loading <token>.ics

Hit = namedtuple('Hit', 'time token username kind status client addr network agent')

# Checked in order; the first match wins. Browsers come last because almost
# every client puts "Mozilla" somewhere in its user agent.
_CLIENTS = (
    ('Google Calendar', ('google-calendar-importer', 'google-calendar', 'googlecalendar')),
    ('Outlook', ('outlook', 'microsoft office', 'microsoft.exchange', 'mseac')),
    ('Apple Calendar', ('dataaccessd', 'calendaragent', 'ical/', 'ios/', 'macos/', 'mac os x/', 'remindd')),
    ('Thunderbird', ('thunderbird', 'lightning')),
    ('ICSx⁵ (Android)', ('icsx5', 'icsdroid', 'davx5')),
    ('Proton Calendar', ('proton',)),
    ('Fastmail', ('fastmail',)),
    ('Script / bot', ('curl', 'wget', 'python', 'go-http', 'java/', 'okhttp', 'bot', 'spider', 'crawl')),
    ('Browser', ('mozilla', 'chrome', 'safari', 'firefox')),
)


def classify_client(agent):
    """A readable client name for a User-Agent string."""
    text = (agent or '').lower()
    if not text or text == '-':
        return 'Unknown'
    for name, needles in _CLIENTS:
        if any(needle in text for needle in needles):
            return name
    return 'Other'


def normalize_ip(addr):
    """The address as written in the log, with IPv4-mapped IPv6 (::ffff:1.2.3.4) shown as IPv4."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def anonymize_ip(addr):
    """Drop the host part of an address: the last IPv4 octet, or all but the first 48 IPv6 bits.

    That is enough to tell a provider or a region apart without storing or
    showing an address that identifies a single device.
    """
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return '?'
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    prefix = 24 if ip.version == 4 else 48
    return str(ipaddress.ip_network(f'{ip}/{prefix}', strict=False).network_address) + f'/{prefix}'


LOCAL_NETWORK = '🏠 Local network'
UNKNOWN_COUNTRY = '❔ Unknown'


def _flag(iso_code):
    """The flag emoji for a two-letter country code, e.g. CH -> 🇨🇭."""
    if len(iso_code) != 2 or not iso_code.isalpha():
        return ''
    return ''.join(chr(0x1F1E6 + ord(c) - ord('A')) for c in iso_code.upper())


def country_lookup(db_path):
    """A function mapping an address to a country label, from a local .mmdb file.

    Works with the free DB-IP "IP to Country Lite" database and MaxMind's
    GeoLite2-Country, which share a layout. The lookup is offline: no address
    leaves the server. Raises ImportError if the maxminddb package is missing
    and OSError/ValueError if the file cannot be opened.
    """
    import maxminddb  # optional dependency, only needed for countries

    reader = maxminddb.open_database(db_path)
    cache = {}

    def lookup(addr):
        if addr in cache:
            return cache[addr]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            label = UNKNOWN_COUNTRY
        else:
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                label = LOCAL_NETWORK
            else:
                try:
                    record = reader.get(str(ip)) or {}
                except ValueError:
                    record = {}
                country = record.get('country') or record.get('registered_country') or {}
                code = country.get('iso_code', '')
                name = (country.get('names') or {}).get('en') or code
                label = f'{_flag(code)} {name}'.strip() if name else UNKNOWN_COUNTRY
        cache[addr] = label
        return label

    return lookup


def load_token_users(tokens_file):
    """Map token -> (username, expiration) from user_tokens.txt."""
    users = {}
    if not os.path.exists(tokens_file):
        return users
    with open(tokens_file, 'r') as f:
        for line in f:
            parts = line.strip().split(':', 2)
            if len(parts) < 2 or not parts[0]:
                continue
            expiration, _level = detail_levels.split_token_rest(parts[2] if len(parts) > 2 else '')
            users[parts[1]] = (parts[0], expiration)
    return users


TokenLabel = namedtuple('TokenLabel', 'name ignored')


def load_token_labels(labels_file):
    """Map token -> TokenLabel(name, ignored) for tokens that are not in user_tokens.txt.

    Set on the Access Log page to tell unknown tokens apart (e.g. a removed
    user whose calendar app still polls) or to leave them out of the figures.
    The file is JSON: {"<token>": {"name": "...", "ignored": false}, ...}.
    """
    try:
        with open(labels_file, 'r') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    labels = {}
    for token, entry in data.items():
        if not isinstance(entry, dict):
            continue
        label = TokenLabel(str(entry.get('name') or '').strip(), entry.get('ignored') is True)
        if label.name or label.ignored:
            labels[str(token)] = label
    return labels


def save_token_labels(labels_file, labels):
    """Write the token labels via a temporary file, dropping entries with no name that are not ignored."""
    data = {
        token: {'name': label.name.strip(), 'ignored': bool(label.ignored)}
        for token, label in sorted(labels.items())
        if label.name.strip() or label.ignored
    }
    directory = os.path.dirname(os.path.abspath(labels_file))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.token_labels_', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write('\n')
        os.replace(tmp_path, labels_file)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _token_of(target):
    """(token, extension) of a request target such as /cal/<token>.ics?x=1, or None."""
    path = unquote(urlsplit(target).path)
    match = _TOKEN_FILE_RE.match(path.rsplit('/', 1)[-1])
    if not match:
        return None
    return match.group('token'), match.group('ext')


def parse_line(line, token_users):
    """A Hit for one access log line, or None if it is not a calendar request.

    Requests for tokens that are not in user_tokens.txt are kept with an empty
    username: they are removed or expired tokens that something still polls.
    """
    # Cheap pre-filter: the regex is only worth running on calendar requests.
    if '.ics' not in line and '.html' not in line:
        return None
    match = _COMBINED_RE.match(line)
    if not match or match.group('method') not in ('GET', 'HEAD'):
        return None
    found = _token_of(match.group('target'))
    if not found:
        return None
    token, ext = found
    try:
        time = datetime.strptime(match.group('time'), _TIME_FORMAT)
    except ValueError:
        return None

    referer = match.group('referer') or ''
    if ext == 'html':
        kind = KIND_VIEWER_PAGE
    elif _token_of(referer.split(' ')[0] or '-') == (token, 'html'):
        kind = KIND_VIEWER_DATA
    else:
        kind = KIND_SUBSCRIPTION

    agent = match.group('agent') or ''
    username = token_users.get(token, ('', ''))[0]
    return Hit(time, token, username, kind, int(match.group('status')),
               classify_client(agent), normalize_ip(match.group('addr')),
               anonymize_ip(match.group('addr')), agent)


def log_files(path):
    """The log at `path` plus its rotated siblings (path.1, path.2.gz, ...), oldest first."""
    if not path:
        return []
    rotated = []
    for candidate in glob.glob(glob.escape(path) + '.*'):
        suffix = candidate[len(path) + 1:]
        number = suffix[:-3] if suffix.endswith('.gz') else suffix
        if number.isdigit():
            rotated.append((int(number), candidate))
    files = [p for _n, p in sorted(rotated, reverse=True)]
    if os.path.exists(path):
        files.append(path)
    return files


def _open(path):
    if path.endswith('.gz'):
        return gzip.open(path, 'rt', encoding='utf-8', errors='replace')
    return open(path, 'r', encoding='utf-8', errors='replace')


def read_hits(path, token_users, since=None):
    """Every calendar request in the log at `path` and its rotations, oldest first.

    `since` (an aware datetime) skips older requests. Returns ``(hits, errors)``,
    where `errors` lists files that could not be read and why.
    """
    hits, errors = [], []
    for file_path in log_files(path):
        try:
            with _open(file_path) as f:
                for line in f:
                    hit = parse_line(line, token_users)
                    if hit and (since is None or hit.time >= since):
                        hits.append(hit)
        except (OSError, EOFError) as e:
            errors.append(f'{file_path}: {e.strerror or e}')
    hits.sort(key=lambda h: h.time)
    return hits, errors
