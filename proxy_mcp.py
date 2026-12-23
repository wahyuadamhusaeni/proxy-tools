"""Read-only local MCP bridge for Proxy Tools, using the same SQLite snapshot."""
import argparse
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from proxies import source_stats
from reports import cutoff


server = FastMCP("proxy_tools_mcp", instructions=(
    "Separate local test results from third-party measurements. "
    "Pool usage counts represent assignments, not successful connections."
))
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
database = Path(__file__).resolve().parent / 'data' / 'proxies.sqlite3'
Protocol = Literal['http', 'https', 'socks4', 'socks5']
PageSize = Annotated[int, Field(ge=1, le=50, description='Number of entries per page')]
Offset = Annotated[int, Field(ge=0, le=1000000, description='Skip this many entries')]


@contextmanager
def snapshot():
    try:
        db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            yield db
        finally:
            db.close()
    except sqlite3.Error as error:
        raise RuntimeError('Buka Proxy Tools untuk menginisialisasi basis data, lalu coba lagi.') from error


def paginate(rows: list, limit: int, offset: int) -> dict[str, Any]:
    end = offset + limit
    return {'items': rows[offset:end], 'total_count': len(rows), 'has_more': end < len(rows),
            'next_offset': end if end < len(rows) else None}


@server.tool(annotations=READ)
def proxy_summary() -> dict[str, Any]:
    """Return collection counts, local status totals, favorites and recent report coverage."""
    with snapshot() as db:
        counts = {'active': 0, 'failed': 0, 'pending': 0}
        counts.update(dict(db.execute('SELECT status,count(*) FROM proxy GROUP BY status')))
        return {'local': counts, 'total': sum(counts.values()),
                'favorites': db.execute('SELECT count(*) FROM favorite').fetchone()[0],
                'reported_24h': db.execute('SELECT count(*) FROM published WHERE checked_at>=?',
                                           (cutoff(),)).fetchone()[0],
                'last_local_check': db.execute('SELECT max(checked_at) FROM proxy').fetchone()[0]}


@server.tool(annotations=READ)
def proxy_protocols() -> dict[str, Any]:
    """Compare local active, failed, pending and total counts by protocol."""
    with snapshot() as db:
        return {'protocols': [dict(row) for row in db.execute("""
            SELECT protocol, count(*) AS total, sum(status='active') AS active,
                   sum(status='failed') AS failed, sum(status='pending') AS pending,
                   round(avg(latency_ms),1) AS local_mean_ms
            FROM proxy GROUP BY protocol ORDER BY protocol
        """)]}


@server.tool(annotations=READ)
def proxy_sources(limit: PageSize = 20, offset: Offset = 0,
                  category: Literal['github', 'web'] | None = None) -> dict[str, Any]:
    """List configured sources, feed counts, failures, last refresh and entries before deduplication.

    Use category='web' for independent websites and APIs, or 'github' for repositories.
    """
    with snapshot() as db:
        rows = [
            {'name': row['name'], 'category': row['category'], 'project': row['project'],
             'feeds': row['feeds'], 'success': row['success'], 'failures': len(row['errors']),
             'entries': row['valid'], 'last_refresh': row['last']}
            for row in source_stats(db) if category is None or row['category'] == category
        ]
        return paginate(rows, limit, offset)


@server.tool(annotations=READ)
def proxy_reports(group_by: Literal['country', 'provider'] = 'provider',
                  protocol: Protocol | None = None, limit: PageSize = 20, offset: Offset = 0) -> dict[str, Any]:
    """Summarize third-party observations in the last 24h by country or provider, including local conflicts."""
    field = 'r.country' if group_by == 'country' else 'r.provider'
    with snapshot() as db:
        rows = db.execute(f"""
            SELECT {field} AS name, count(*) AS entries, round(avg(r.latency_ms),2) AS mean_ms,
                   sum(p.status='failed') AS failed_locally, max(r.checked_at) AS latest
            FROM published r JOIN proxy p USING(url)
            WHERE r.checked_at>=? AND (? IS NULL OR p.protocol=?)
            GROUP BY {field} ORDER BY entries DESC, name
        """, (cutoff(), protocol, protocol))
        return paginate([dict(row) for row in rows], limit, offset)


@server.tool(annotations=READ)
def proxy_pool_status() -> dict[str, Any]:
    """Return counts of enabled and paused private members, assignments and last use, by protocol."""
    with snapshot() as db:
        rows = db.execute("""
            SELECT protocol, count(*) AS members, sum(enabled) AS enabled,
                   sum(1-enabled) AS paused, sum(uses) AS assignments, max(last_used) AS last_used
            FROM pool_member GROUP BY protocol ORDER BY protocol
        """)
        return {'strategy': 'round-robin', 'protocols': [dict(row) for row in rows]}


@server.tool(annotations=READ)
def proxy_local_results(protocol: Protocol | None = None, limit: PageSize = 20, offset: Offset = 0) -> dict[str, Any]:
    """List locally measured active addresses ordered by latency, with protocol and test time."""
    with snapshot() as db:
        where = "status='active' AND (? IS NULL OR protocol=?)"
        total = db.execute('SELECT count(*) FROM proxy WHERE ' + where, (protocol, protocol)).fetchone()[0]
        rows = db.execute('SELECT url,protocol,latency_ms,checked_at FROM proxy WHERE ' + where +
                          ' ORDER BY latency_ms,url LIMIT ? OFFSET ?', (protocol, protocol, limit, offset))
        end = offset + limit
        return {'items': [dict(row) for row in rows], 'total_count': total,
                'has_more': end < total, 'next_offset': end if end < total else None}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Proxy Tools MCP over stdio')
    parser.add_argument('--db', type=Path, default=database)
    database = parser.parse_args().db
    server.run(transport='stdio')
