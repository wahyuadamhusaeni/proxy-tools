"""Local inventory for explicitly configured private proxy endpoints."""
from ipaddress import ip_address, ip_network
import secrets
from urllib.parse import urlsplit

from proxies import PROTOCOLS, timestamp


SCHEMA = """
CREATE TABLE IF NOT EXISTS pool_member (
    id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE,
    protocol TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    uses INTEGER NOT NULL DEFAULT 0, last_used TEXT
);
CREATE TABLE IF NOT EXISTS pool_cursor (scope TEXT PRIMARY KEY, last_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pool_auth (id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pool_check (
    member_id INTEGER PRIMARY KEY REFERENCES pool_member(id),
    status TEXT NOT NULL, latency_ms INTEGER, exit_ip TEXT, error TEXT, checked_at TEXT NOT NULL
);
"""
NETWORKS = tuple(ip_network(cidr) for cidr in (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '::1/128', 'fc00::/7'
))
READY = "pool_member.enabled=1 AND pool_check.status='active'"


def normalize(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 128 or any(c.isspace() or c in '%?#' for c in value):
        raise ValueError
    endpoint = urlsplit(value)
    if (endpoint.scheme not in PROTOCOLS or not endpoint.port or endpoint.username is not None
            or endpoint.path not in ('', '/')):
        raise ValueError
    host = ip_address(endpoint.hostname)
    if not any(host in network for network in NETWORKS):
        raise ValueError
    literal = f'[{host}]' if host.version == 6 else str(host)
    return f'{endpoint.scheme}://{literal}:{endpoint.port}', endpoint.scheme


def key(db, renew=False):
    if renew:
        db.execute('INSERT OR REPLACE INTO pool_auth VALUES (1,?)', (secrets.token_urlsafe(32),))
    row = db.execute('SELECT token FROM pool_auth WHERE id=1').fetchone()
    return row[0] if row else None


def members(db, ready_only=False):
    where = ' WHERE ' + READY if ready_only else ''
    return [dict(row) for row in db.execute("""
        SELECT pool_member.*, pool_check.status AS check_status, pool_check.latency_ms,
               pool_check.exit_ip, pool_check.error AS check_error, pool_check.checked_at
        FROM pool_member LEFT JOIN pool_check ON pool_member.id = pool_check.member_id
    """ + where + ' ORDER BY pool_member.id')]


def save_checks(db, results):
    db.executemany("""
        INSERT OR REPLACE INTO pool_check (status, latency_ms, exit_ip, error, checked_at, member_id)
        SELECT ?, ?, ?, ?, ?, id FROM pool_member WHERE id=?
    """, results)


def rotate(db, protocol):
    # Hold the write lock across selection, cursor movement and accounting.
    db.execute('BEGIN IMMEDIATE')
    row = db.execute(f"""
        SELECT pool_member.id FROM pool_member JOIN pool_check ON pool_member.id=pool_check.member_id
        WHERE {READY} AND (?='' OR protocol=?)
        ORDER BY pool_member.id <= coalesce((SELECT last_id FROM pool_cursor WHERE scope=?),0), pool_member.id
        LIMIT 1
    """, (protocol, protocol, protocol)).fetchone()
    if not row:
        return None
    db.execute('INSERT OR REPLACE INTO pool_cursor VALUES (?, ?)', (protocol, row[0]))
    db.execute('UPDATE pool_member SET uses=uses+1, last_used=? WHERE id=?', (timestamp(), row[0]))
    return dict(db.execute('SELECT * FROM pool_member WHERE id=?', (row[0],)).fetchone())
