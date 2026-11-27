import streamlit as st
import altair as alt
import pandas as pd
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import access_stats
import config_io

CONFIG_FILE = os.path.join(ROOT, 'config.ini')
TOKENS_FILE = os.path.join(ROOT, 'user_tokens.txt')
LABELS_FILE = os.path.join(ROOT, 'token_labels.json')
RANGES = {'Last 24 hours': 1, 'Last 7 days': 7, 'Last 30 days': 30, 'Last 90 days': 90, 'Everything in the log': None}

st.set_page_config(
    page_title="Access Log — iCalSyncHub",
    page_icon="📈",
    layout="wide",
)

st.title("Access Log")
st.caption(
    "Who fetches their calendar and from which app, read from the web server's access log. "
    "A calendar app polls on its own schedule, so a hit means the subscription is alive, "
    "not that someone looked at it."
)

config = config_io.load_config(CONFIG_FILE)
log_path = config.get('settings', 'access_log_path', fallback='').strip()
try:
    show_ips = config.getboolean('settings', 'access_log_show_ips', fallback=False)
except ValueError:
    show_ips = False
geoip_path = config.get('settings', 'geoip_database', fallback='').strip()

SETUP_HELP = """
Point the web server at a log file of its own for calendar requests, in the standard *combined* format,
then enter that path as **Access log file** on the Settings page.

**nginx** (inside the `server` block that serves the output directory):

```nginx
location ~ "[A-Za-z0-9_-]{16,}\\.(ics|html)$" {
    access_log /var/log/nginx/icalsync_access.log combined;
}
```

**Apache**:

```apache
SetEnvIf Request_URI "[A-Za-z0-9_-]{16,}\\.(ics|html)$" icalsync
CustomLog ${APACHE_LOG_DIR}/icalsync_access.log combined env=icalsync
```

The server's main access log works too, it is just bigger to read. Rotated files next to it
(`.1`, `.2.gz`, …) are read as well. The user running Streamlit needs read access to the log
(on Debian/Ubuntu: `sudo usermod -aG adm <user>`, then restart Streamlit).
"""

if not log_path:
    st.info("No access log is configured yet.")
    st.markdown(SETUP_HELP)
    st.stop()

files = access_stats.log_files(log_path)
if not files:
    st.error(f"The access log `{log_path}` does not exist.")
    st.markdown(SETUP_HELP)
    st.stop()


def _file_signature(paths):
    """Changes whenever a log file is written or rotated, which invalidates the cache."""
    signature = []
    for path in paths:
        try:
            stat = os.stat(path)
            signature.append((path, stat.st_mtime, stat.st_size))
        except OSError:
            signature.append((path, None, None))
    return tuple(signature)


@st.cache_data(show_spinner="Reading the access log…", max_entries=8)
def load_hits(path, days, signature, tokens_mtime, columns):
    # `signature`, `tokens_mtime` and `columns` are unused in the body but are part
    # of the cache key, so a write to the log or user_tokens.txt reloads, and so does
    # a change to the Hit fields in access_stats.py (the key only covers this file's
    # code). Their names must not start with "_": st.cache_data leaves such
    # arguments out of the key.
    token_users = access_stats.load_token_users(TOKENS_FILE)
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    hits, errors = access_stats.read_hits(path, token_users, since)
    frame = pd.DataFrame(hits, columns=access_stats.Hit._fields)
    if not frame.empty:
        # Log lines carry their own offset; show everything in the server's local time.
        frame['time'] = pd.to_datetime(frame['time'], utc=True).dt.tz_convert(None) + _utc_offset()
    return frame, errors


def _utc_offset():
    return pd.Timedelta(datetime.now().astimezone().utcoffset())


col_range, col_viewer = st.columns([1, 2])
with col_range:
    range_label = st.selectbox("Time range", list(RANGES), index=2)
with col_viewer:
    st.write("")
    include_viewer_data = st.toggle(
        "Count the viewer page's own calendar loads",
        value=False,
        help="Opening the HTML viewer also fetches the .ics file. Off: each visit counts once, as a viewer visit.",
    )

tokens_mtime = os.path.getmtime(TOKENS_FILE) if os.path.exists(TOKENS_FILE) else None
hits, read_errors = load_hits(log_path, RANGES[range_label], _file_signature(files), tokens_mtime,
                              access_stats.Hit._fields)
for message in read_errors:
    st.error(f"Could not read {message}")
if read_errors and any('Permission denied' in m for m in read_errors):
    st.caption("The user running Streamlit needs read access to the log, e.g. by being in the `adm` group.")

if not include_viewer_data and not hits.empty:
    hits = hits[hits['kind'] != access_stats.KIND_VIEWER_DATA]



@st.cache_resource(max_entries=2)
def _country_lookup(path, mtime):
    # `mtime` is part of the key so a refreshed database file is reopened.
    return access_stats.country_lookup(path)


# Countries come from a local database file, so no address leaves the server.
show_countries = False
if geoip_path:
    try:
        lookup = _country_lookup(geoip_path, os.path.getmtime(geoip_path))
    except ImportError:
        st.warning("Countries need the `maxminddb` package: `.venv/bin/pip install maxminddb`, then restart Streamlit.")
    except (OSError, ValueError) as e:
        st.warning(f"Could not open the GeoIP database `{geoip_path}`: {e}")
    else:
        show_countries = True
        if not hits.empty:
            hits = hits.assign(country=hits['addr'].map(lookup))

# With full addresses turned off, everything that lists addresses uses the network instead.
ADDR_COL = 'addr' if show_ips else 'network'
ADDR_LABEL = 'IP' if show_ips else 'Network'


def distinct(values):
    return ', '.join(sorted(set(values)))


token_users = access_stats.load_token_users(TOKENS_FILE)
now = datetime.now()


def expiry_label(expiration):
    if not expiration:
        return 'active'
    try:
        return 'expired' if datetime.fromisoformat(expiration) < now else 'active'
    except ValueError:
        return 'active'


def ago(moment):
    if pd.isna(moment):
        return 'never'
    seconds = int((now - moment.to_pydatetime()).total_seconds())
    if seconds < 60:
        return 'just now'
    if seconds < 3600:
        return f'{seconds // 60}m ago'
    if seconds < 86400:
        return f'{seconds // 3600}h ago'
    return f'{seconds // 86400}d ago'


token_labels = access_stats.load_token_labels(LABELS_FILE)


def unknown_name(token):
    """How a token that is not in user_tokens.txt is shown: its given name, or a prefix.

    Only a prefix of the token is ever shown: a full token is a working link if it is still live.
    """
    label = token_labels.get(token)
    return f'{label.name} (unknown token)' if label and label.name else f'(unknown token {token[:8]}…)'


all_unknown = hits
ignored_tokens = {token for token, label in token_labels.items() if label.ignored and token not in token_users}
if not hits.empty:
    is_known = hits['token'].isin(token_users.keys())
    hits.loc[~is_known, 'username'] = hits.loc[~is_known, 'token'].map(unknown_name)
    # Ignored tokens stay listed under Unknown tokens (to un-ignore them) but are
    # left out of every figure.
    all_unknown = hits[~is_known]
    hits = hits[~hits['token'].isin(ignored_tokens)]
known = hits[hits['token'].isin(token_users.keys())] if not hits.empty else hits
unknown = hits[~hits['token'].isin(token_users.keys())] if not hits.empty else hits
unknown_names = set(unknown['username']) if not unknown.empty else set()
active_users = {name for name, exp in token_users.values() if expiry_label(exp) == 'active'}
seen_users = set(known['username']) if not known.empty else set()
silent_users = sorted(active_users - seen_users, key=str.lower)

# ── Summary metrics ──────────────────────────────────────────────────────────
m1, m2, m3, m4 = st.columns(4)
m1.metric("Requests", len(hits))
m2.metric("Users seen", f"{len(seen_users)} / {len(token_users)}")
m3.metric("Active users not seen", len(silent_users))
m4.metric("Unknown-token requests", len(unknown))

# ── Per-user table ───────────────────────────────────────────────────────────
st.write("## Per user")

rows = []
for token, (username, expiration) in token_users.items():
    mine = known[known['token'] == token] if not known.empty else known
    subs = mine[mine['kind'] == access_stats.KIND_SUBSCRIPTION] if not mine.empty else mine
    last = mine['time'].max() if not mine.empty else pd.NaT
    latest = mine.loc[mine['time'].idxmax()] if not mine.empty else None
    row = {
        'User': username,
        'Token': expiry_label(expiration),
        'Last access': last,
        'Ago': ago(last),
        'Subscription polls': len(subs),
        'Viewer visits': int((mine['kind'] == access_stats.KIND_VIEWER_PAGE).sum()) if not mine.empty else 0,
        'Clients': distinct(subs['client']) if not subs.empty else '',
        'Failed': int((mine['status'] >= 400).sum()) if not mine.empty else 0,
        f'{ADDR_LABEL}s': mine[ADDR_COL].nunique() if not mine.empty else 0,
    }
    # The network is only a masked form of the IP, so show one or the other.
    row[f'Last {ADDR_LABEL}' if show_ips else 'Last network'] = latest[ADDR_COL] if latest is not None else ''
    if show_countries:
        row['Countries'] = distinct(mine['country']) if not mine.empty else ''
    rows.append(row)

if rows:
    table = pd.DataFrame(rows).sort_values('Last access', ascending=False, na_position='last')
    st.dataframe(
        table,
        hide_index=True,
        width="stretch",
        column_config={
            'Last access': st.column_config.DatetimeColumn('Last access', format='YYYY-MM-DD HH:mm'),
            'Failed': st.column_config.NumberColumn('Failed', help='Requests answered with a 4xx/5xx status'),
            f'{ADDR_LABEL}s': st.column_config.NumberColumn(
                f'{ADDR_LABEL}s', help=f'Distinct {ADDR_LABEL.lower()}s in this range; the list is under Requests by user'),
            'Last IP': st.column_config.TextColumn('Last IP', help='Client address of the latest request'),
            'Last network': st.column_config.TextColumn(
                'Last network', help='Address with the host part removed (IPv4 /24, IPv6 /48)'),
        },
    )
else:
    st.info("There are no users in user_tokens.txt.")

if silent_users:
    st.warning(
        f"No requests in this range from {len(silent_users)} active user(s): "
        + ', '.join(silent_users)
        + ". Their calendar may never have been subscribed, or the subscription was removed."
    )

# ── Unknown tokens ───────────────────────────────────────────────────────────
def render_unknown_tokens():
    for message in st.session_state.pop('labels_flash', []):
        st.success(message)

    if not all_unknown.empty:
        st.write("## Unknown tokens")
        st.caption(
            "Requests for tokens that are not in user_tokens.txt, usually removed users whose "
            "calendar app still polls. A 404 here means the link is already dead. "
            "Give a token a name to recognise it in the chart and the tables above, "
            "or tick Ignore to leave it out of every figure on this page."
        )
        summary = (
            all_unknown.groupby('token')
            .agg(requests=('time', 'size'), last=('time', 'max'),
                 statuses=('status', lambda s: ', '.join(str(x) for x in sorted(set(s)))),
                 clients=('client', distinct),
                 **({'countries': ('country', distinct)} if show_countries else {}))
            .sort_values('last', ascending=False)
        )
        summary.insert(0, 'ignored', summary.index.isin(ignored_tokens))
        summary = summary.sort_values(['ignored', 'last'], ascending=[True, False])
        # The full token stays in the (hidden) index so a name can be saved for it;
        # only a prefix is shown.
        summary.insert(0, 'name', [token_labels[t].name if t in token_labels else '' for t in summary.index])
        summary.insert(0, 'prefix', summary.index.str[:8] + '…')
        with st.form('token_labels'):
            edited = st.data_editor(
                summary,
                hide_index=True,
                width="stretch",
                disabled=[c for c in summary.columns if c not in ('name', 'ignored')],
                column_order=['prefix', 'name', 'ignored'] + [c for c in summary.columns if c not in ('prefix', 'name', 'ignored')],
                column_config={
                    'prefix': 'Token',
                    'name': st.column_config.TextColumn('Name', help='Leave empty to remove the name', max_chars=60),
                    'ignored': st.column_config.CheckboxColumn('Ignore', help='Leave this token out of every figure on this page'),
                    'requests': 'Requests',
                    'last': st.column_config.DatetimeColumn('Last request', format='YYYY-MM-DD HH:mm'),
                    'statuses': 'Statuses',
                    'clients': 'Clients',
                    'countries': 'Countries',
                },
                key='token_labels_editor',
            )
            save_names = st.form_submit_button("Save")
        if ignored_tokens & set(summary.index):
            st.caption(f"{len(ignored_tokens & set(summary.index))} ignored token(s) are left out of all figures above.")
        if save_names:
            labels = dict(token_labels)
            for token, row in edited.iterrows():
                # A cleared cell can come back as None or NaN.
                name = '' if pd.isna(row['name']) else str(row['name']).strip()
                labels[token] = access_stats.TokenLabel(name, bool(row['ignored']))
            empty = access_stats.TokenLabel('', False)
            changed = {t for t in set(labels) | set(token_labels) if labels.get(t, empty) != token_labels.get(t, empty)}
            if not changed:
                st.info("No changes to save.")
            else:
                try:
                    access_stats.save_token_labels(LABELS_FILE, labels)
                except OSError as e:
                    st.error(f"Could not save the names: {e}")
                else:
                    st.session_state['labels_flash'] = [f"Saved changes to {len(changed)} token(s)."]
                    st.rerun()



if hits.empty:
    st.info(f"No calendar requests found in `{log_path}` for this range.")
    # Still list the unknown tokens: if all of them are ignored, this is where they are un-ignored.
    render_unknown_tokens()
    st.stop()

# ── Requests over time ───────────────────────────────────────────────────────
st.write("## Requests per day")
per_day = (
    hits.assign(day=hits['time'].dt.floor('D'))
    .groupby(['day', 'username'])
    .size()
    .reset_index(name='requests')
)
st.altair_chart(
    alt.Chart(per_day).mark_bar().encode(
        x=alt.X('day:T', title=None, timeUnit='yearmonthdate'),
        y=alt.Y('requests:Q', title='Requests', stack=True),
        color=alt.Color('username:N', title='User'),
        tooltip=[
            alt.Tooltip('day:T', title='Day', format='%Y-%m-%d'),
            alt.Tooltip('username:N', title='User'),
            alt.Tooltip('requests:Q', title='Requests'),
        ],
    ).properties(height=280),
    use_container_width=True,
)

breakdowns = st.columns(3 if show_countries else 2)
col_clients, col_kinds = breakdowns[0], breakdowns[1]
with col_clients:
    st.write("#### Clients")
    st.dataframe(
        hits.groupby('client').agg(requests=('time', 'size'), users=('username', 'nunique'))
        .sort_values('requests', ascending=False),
        width="stretch",
    )
with col_kinds:
    st.write("#### Request types")
    st.dataframe(
        hits.groupby('kind').size().rename('requests').sort_values(ascending=False),
        width="stretch",
    )
if show_countries:
    with breakdowns[2]:
        st.write("#### Countries")
        st.dataframe(
            hits.groupby('country').agg(requests=('time', 'size'), users=('username', 'nunique'))
            .sort_values('requests', ascending=False),
            width="stretch",
        )

# ── Recent requests for one user ─────────────────────────────────────────────
st.write("## Requests by user")
choices = sorted(set(hits['username']), key=lambda name: (name in unknown_names, name.lower()))
chosen = st.selectbox("User", choices)
user_hits = hits[hits['username'] == chosen]

st.write(f"#### {ADDR_LABEL}s")
addresses = (
    user_hits.groupby(ADDR_COL)
    .agg(**({'country': ('country', 'first')} if show_countries else {}),
         requests=('time', 'size'), first=('time', 'min'), last=('time', 'max'),
         clients=('client', distinct))
    .sort_values('last', ascending=False)
    .reset_index()
)
st.dataframe(
    addresses,
    hide_index=True,
    width="stretch",
    column_config={
        ADDR_COL: ADDR_LABEL,
        'country': 'Country',
        'requests': 'Requests',
        'first': st.column_config.DatetimeColumn('First seen', format='YYYY-MM-DD HH:mm'),
        'last': st.column_config.DatetimeColumn('Last seen', format='YYYY-MM-DD HH:mm'),
        'clients': 'Clients',
    },
)
if not show_ips:
    st.caption("Full IP addresses are hidden. Turn them on under Settings → Logging.")

st.write("#### Requests")
columns = ['time', 'kind', 'status', 'client', ADDR_COL]
columns += (['country'] if show_countries else []) + ['agent']
recent = user_hits.sort_values('time', ascending=False).head(500)
st.dataframe(
    recent[columns],
    hide_index=True,
    width="stretch",
    column_config={
        'time': st.column_config.DatetimeColumn('Time', format='YYYY-MM-DD HH:mm:ss'),
        'kind': 'Type',
        'status': 'Status',
        'client': 'Client',
        'addr': 'IP',
        'network': st.column_config.TextColumn('Network', help='Address with the host part removed'),
        'country': 'Country',
        'agent': 'User agent',
    },
)
if len(recent) == 500:
    st.caption("Showing the latest 500 requests.")

render_unknown_tokens()
