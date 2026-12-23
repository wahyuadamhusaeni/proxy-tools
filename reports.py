"""Read timestamped public measurements without contacting the listed addresses."""
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import json
import math
import re

from proxies import GEONODE, MAX_LIST, PROTOCOLS, PROXORA, is_public, paged_records, request_https, timestamp


GITHUB = 'https://raw.githubusercontent.com/'
SNAPSHOTS = {
    'Hproxy': ('hproxy-com/free-proxy-list', 'live.json'),
    'Dahono': ('Dahono-com/free-proxy-list', 'proxies/proxies.json'),
}
REPORTS = {
    'Litport': GITHUB + 'litportnet/free-proxy-list/live/proxies/all.json',
    'ProxyScrape': GITHUB + 'ProxyScrape/free-proxy-list/main/proxies/all/data.json',
    'Maximilian Feix': GITHUB + 'maximilianfeix/free-proxy-list/main/proxies.json',
    'GProxy': GITHUB + 'gproxynet/free-proxy-list/main/proxies.json',
    'ProxMint': GITHUB + 'proxmint/free-proxy-list/main/proxies/all.json',
    'GeoNode': GEONODE.format(1),
    'Proxora': PROXORA.format(1),
    **{name: GITHUB + repo + '/main/' + path for name, (repo, path) in SNAPSHOTS.items()},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS observation (
    provider TEXT NOT NULL, url TEXT NOT NULL, country TEXT, latency_ms REAL NOT NULL,
    measured_at TEXT NOT NULL, uptime REAL, time_kind TEXT NOT NULL,
    PRIMARY KEY (provider, url)
);
CREATE INDEX IF NOT EXISTS observation_url ON observation(url, measured_at DESC);
CREATE TABLE IF NOT EXISTS published (
    url TEXT PRIMARY KEY, provider TEXT NOT NULL, country TEXT, latency_ms REAL NOT NULL,
    checked_at TEXT NOT NULL, uptime REAL, time_kind TEXT NOT NULL, reports INTEGER
);
CREATE INDEX IF NOT EXISTS reported_latency ON published(latency_ms, url);
CREATE TABLE IF NOT EXISTS report_sync (
    provider TEXT PRIMARY KEY, fetched_at TEXT, error TEXT
);
"""


def decode_time(value):
    if isinstance(value, (float, int)):
        return datetime.fromtimestamp(value, timezone.utc)
    return datetime.fromisoformat(str(value)).astimezone(timezone.utc)


def normalize(item, publication, now):
    if not isinstance(item, dict) or item.get('alive') is False:
        return
    endpoint = item.get('proxy') or f"{item.get('ip') or item.get('host')}:{item.get('port')}"
    host, port = endpoint.rsplit(':', 1)
    address = ip_address(host.strip('[]'))
    if not is_public(address) or not 0 < int(port) <= 65535:
        return
    host = str(address) if address.version == 4 else f'[{address}]'
    latency = float(item.get('latency_ms', item.get('latency', item.get('latencyMs'))))
    if not math.isfinite(latency) or not 0 < latency <= 120000:
        return
    measured = (item.get('last_checked') or item.get('checked_at') or item.get('lastChecked')
                or item.get('last_checked_at'))
    at = decode_time(measured or publication)
    if at < now - timedelta(days=1) or at > now + timedelta(minutes=5):
        return
    country = str(item.get('country_code') or item.get('country')).upper()
    if not re.fullmatch('[A-Z]{2}', country):
        country = None
    uptime = next((item[key] for key in ('uptime_24h', 'uptime_percent', 'uptimePct', 'upTime', 'uptime')
                   if key in item), None)
    if not isinstance(uptime, (float, int)) or not 0 <= uptime <= 100:
        uptime = None
    protocols = item.get('protocols') or [item.get('protocol') or item.get('ptype')]
    for protocol in protocols:
        if protocol in PROTOCOLS:
            yield (f'{protocol}://{host}:{int(port)}', country, round(latency, 2),
                   at.isoformat(timespec='seconds'), uptime, 'check' if measured else 'publication')


def download_report(name, cancel):
    url = REPORTS[name]
    publication = None
    if name in SNAPSHOTS:
        # Use the timestamp and data from the same file revision.
        repo, path = SNAPSHOTS[name]
        history = f'https://api.github.com/repos/{repo}/commits?path={path}&per_page=1'
        code, body, _ = request_https(history, 15, MAX_LIST, cancel=cancel)
        if code != 200:
            raise ValueError(f'GitHub HTTP {code}')
        revision = json.loads(body)[0]
        publication = revision['commit']['committer']['date']
        url = f"{GITHUB}{repo}/{revision['sha']}/{path}"
    results = {}
    now = datetime.now(timezone.utc)
    if name in ('GeoNode', 'Proxora'):
        records = paged_records(url, cancel)
    else:
        code, body, _ = request_https(url, 15, MAX_LIST, cancel=cancel)
        if code != 200:
            raise ValueError(f'HTTP {code}')
        data = json.loads(body)
        if name == 'ProxMint':
            records = data['proxies']
            publication = data['updatedAt']
        else:
            records = data
    for item in records:
        if cancel.is_set():
            return []
        try:
            for row in normalize(item, publication, now):
                if row[0] not in results or row[3] > results[row[0]][3]:
                    results[row[0]] = row
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    if not results:
        raise ValueError('Tidak ada laporan valid dalam 24 jam terakhir')
    return list(results.values())


def replace_reports(db, updates):
    # Keep prior data on partial failures. Publish only after rebuilding the entire match set.
    db.execute('BEGIN IMMEDIATE')
    for provider, (rows, error) in updates.items():
        if not error:
            db.execute('DELETE FROM observation WHERE provider=?', (provider,))
            db.executemany('INSERT INTO observation VALUES (?, ?, ?, ?, ?, ?, ?)',
                           ((provider, *row) for row in rows))
        db.execute('INSERT OR REPLACE INTO report_sync VALUES (?, ?, ?)', (provider, timestamp(), error))
    match_collection(db)


def match_collection(db):
    db.execute('DELETE FROM published')
    db.execute("""
        INSERT INTO published
        WITH ranked AS (
            SELECT *, row_number() OVER (PARTITION BY url ORDER BY measured_at DESC, provider) AS priority,
                   count(*) OVER (PARTITION BY url) AS reports
            FROM observation WHERE measured_at >= ?
        )
        SELECT url, provider, country, latency_ms, measured_at, uptime, time_kind, reports
        FROM ranked WHERE priority = 1 AND EXISTS (SELECT 1 FROM proxy WHERE proxy.url=ranked.url)
    """, (cutoff(),))


def cutoff():
    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec='seconds')
