import argparse
from contextlib import contextmanager
import csv
from http.client import HTTPConnection, HTTPException
import io
import secrets
import sys
from pathlib import Path
import sqlite3
from threading import Event, Lock, Thread, Timer
import webbrowser
from datetime import datetime, timedelta, timezone

import ijson
from flask import Flask, Response, abort, jsonify, render_template, request, stream_with_context
from waitress import create_server

import pool
import reports
import transfers
import update_schedule as schedule
from proxies import (CHECK_URL, MAX_LIST, PROTOCOLS, SOURCES, check_proxy,
                     completed_batches, fetch_feed, source_stats, timestamp)


SCHEMA = '''
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS proxy (
    url TEXT PRIMARY KEY, protocol TEXT NOT NULL, added_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', latency_ms INTEGER, exit_ip TEXT,
    error TEXT, checked_at TEXT
);
CREATE TABLE IF NOT EXISTS origin (
    url TEXT NOT NULL REFERENCES proxy(url), name TEXT NOT NULL, PRIMARY KEY (url, name)
);
CREATE INDEX IF NOT EXISTS status_idx ON proxy(status);
CREATE INDEX IF NOT EXISTS protocol_idx ON proxy(protocol);
CREATE INDEX IF NOT EXISTS origin_name_idx ON origin(name, url);
CREATE INDEX IF NOT EXISTS newest_idx ON proxy(added_at DESC, url);
CREATE INDEX IF NOT EXISTS latency_idx ON proxy(latency_ms IS NULL, latency_ms, url);
CREATE INDEX IF NOT EXISTS checked_idx ON proxy(checked_at IS NULL, checked_at DESC, url);
CREATE TABLE IF NOT EXISTS feed (
    url TEXT PRIMARY KEY, name TEXT NOT NULL, fetched_at TEXT NOT NULL,
    valid INTEGER NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS favorite (url TEXT PRIMARY KEY REFERENCES proxy(url));
''' + reports.SCHEMA + pool.SCHEMA + schedule.SCHEMA


def report_view(measurement):
    return f"""(SELECT p.url, p.protocol, p.added_at, {measurement},
        CASE WHEN p.checked_at >= ? THEN p.status ELSE 'pending' END AS local_status,
        r.provider, r.uptime, r.country, r.time_kind, r.reports
        FROM published r JOIN proxy p ON p.url=r.url WHERE r.checked_at >= ?) AS proxy"""


REPORT_VIEW = report_view("'reported' AS status, r.latency_ms, NULL AS exit_ip, NULL AS error, r.checked_at")
ACTIVE_REPORT_VIEW = report_view("""p.status, p.latency_ms, p.exit_ip, p.error, p.checked_at,
    r.latency_ms AS provider_latency_ms, r.checked_at AS provider_checked_at""")

SORTS = {
    'newest': 'added_at DESC, url',
    'fastest': 'latency_ms IS NULL, latency_ms, url',
    'address': 'url',
    'checked': 'checked_at IS NULL, checked_at DESC, url',
}


@contextmanager
def database(path):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA cache_size=-32768')
    connection.execute('PRAGMA synchronous=NORMAL')
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def save_entries(connection, entries, source):
    now = timestamp()
    result = connection.executemany('INSERT OR IGNORE INTO proxy(url, protocol, added_at) VALUES (?, ?, ?)',
                                    ((url, protocol, now) for url, protocol in entries))
    connection.executemany('INSERT OR IGNORE INTO origin VALUES (?, ?)',
                           ((url, source) for url, _ in entries))
    return result.rowcount


def selection(filters, cutoff=None):
    if any(not isinstance(filters.get(key, ''), str)
           for key in ('status', 'protocol', 'source', 'q', 'url', 'sort', 'country', 'provider')):
        abort(400, 'Filter tidak valid.')
    clauses, values = [], []
    table = 'proxy'
    if filters.get('status') == 'reported':
        local = filters.get('local', '')
        if local not in ('', 'pending', 'active', 'failed'):
            abort(400, 'Status lokal tidak valid.')
        table = ACTIVE_REPORT_VIEW if local == 'active' else REPORT_VIEW
        cutoff = cutoff or reports.cutoff()
        values.extend([cutoff, cutoff])
        if local == 'active':
            clauses.append("status = 'active' AND checked_at >= ?")
            values.append(cutoff)
        elif local:
            clauses.append('local_status = ?')
            values.append(local)
        for key in ('country', 'provider'):
            if filters.get(key):
                clauses.append(f'{key} = ?')
                values.append(filters[key])
    if filters.get('favorite') == '1':
        clauses.append('url IN (SELECT url FROM favorite)')
    if filters.get('hours'):
        hours = number(filters, 'hours', 24, 1, 720)
        clauses.append('checked_at >= ?')
        values.append((datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec='seconds'))
    for field, options in [('status', ('pending', 'active', 'failed')), ('protocol', PROTOCOLS)]:
        value = filters.get(field)
        if value in options:
            clauses.append(f'{field} = ?')
            values.append(value)
    if source := filters.get('source'):
        clauses.append('url IN (SELECT url FROM origin WHERE name = ?)')
        values.append(source)
    if query := str(filters.get('q', '')).strip()[:150]:
        clauses.append("instr(lower(url), lower(?)) + instr(coalesce(exit_ip, ''), ?) > 0")
        values.extend((query, query))
    if filters.get('max_latency'):
        clauses.append('latency_ms <= ?')
        values.append(number(filters, 'max_latency', 0, 50, 30000))
    if url := filters.get('url'):
        clauses.append('url = ?')
        values.append(url)
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    default = 'fastest' if table == ACTIVE_REPORT_VIEW else 'newest'
    return table, where, values, SORTS.get(filters.get('sort'), SORTS[default])


def number(params, key, default, minimum, maximum):
    try:
        return max(minimum, min(maximum, int(params.get(key, default))))
    except (TypeError, ValueError):
        return default


def proxy_rows(connection, table, where, args, tail):
    return connection.execute('''SELECT proxy.*,
        EXISTS (SELECT 1 FROM favorite WHERE favorite.url = proxy.url) AS favorite,
        (SELECT group_concat(name, ', ') FROM origin WHERE origin.url = proxy.url) AS sources
        FROM ''' + table + where + tail, args)


class Jobs:
    def __init__(self):
        self.lock = Lock()
        self.cancel = Event()
        self.state = {'id': 0, 'kind': '', 'status': 'idle', 'done': 0, 'total': 0, 'active': 0,
                      'added': 0, 'errors': []}

    def snapshot(self):
        with self.lock:
            return {**self.state, 'errors': self.state['errors'][:]}

    def progress(self, *, done=0, active=0, added=0, error=None):
        with self.lock:
            self.state['done'] += done
            self.state['active'] += active
            self.state['added'] += added
            if error:
                self.state['errors'].append(error)

    def stop(self):
        with self.lock:
            if self.state['status'] == 'running':
                self.state['status'] = 'stopping'
                self.cancel.set()

    def start(self, kind, total, operation, automatic=False):
        def run():
            try:
                operation()
                state = self.snapshot()
                if self.cancel.is_set():
                    result = 'stopped'
                elif state['errors'] and len(state['errors']) == state['total']:
                    result = 'error'
                else:
                    result = 'finished'
            except Exception:
                app.logger.exception('Background job failed')
                self.progress(error='Proses gagal. Lihat terminal untuk detail.')
                result = 'error'
            if automatic:
                try:
                    outcome = 'partial' if result == 'finished' and self.snapshot()['errors'] else result
                    with store() as db:
                        schedule.finish(db, kind, outcome)
                except sqlite3.Error:
                    app.logger.exception('Failed to save schedule result')
                    self.progress(error='Riwayat pembaruan tidak dapat disimpan.')
            with self.lock:
                self.state['status'] = result

        with self.lock:
            if self.state['status'] in ('running', 'stopping'):
                if automatic:
                    return
                abort(409, 'Tunggu sampai proses yang sedang berjalan selesai.')
            if automatic:
                with store() as db:
                    if not schedule.claim(db, kind):
                        return
            self.cancel.clear()
            self.state = {'id': self.state['id'] + 1, 'kind': kind, 'status': 'running', 'done': 0, 'total': total,
                          'active': 0, 'added': 0, 'errors': [], 'automatic': automatic}
            Thread(target=run, daemon=True).start()
            return dict(self.state)


app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=MAX_LIST * 2, TRUSTED_HOSTS=['127.0.0.1', 'localhost'])
jobs = Jobs()


@app.before_request
def protect_local_actions():
    if request.path.startswith('/api/v1/'):
        with store() as db:
            key = pool.key(db)
        header = request.headers.get('Authorization', '')
        if not key or not secrets.compare_digest(header.encode(), f'Bearer {key}'.encode()):
            return jsonify(error='Kunci API tidak valid.'), 401
        return
    if request.path.startswith('/api/pool/') and request.headers.get('Origin') != request.host_url.rstrip('/'):
        abort(403, 'Gunakan dashboard lokal atau API v1 dengan kunci API.')
    if request.method == 'POST' and request.headers.get('X-Proxy-Tools') != '1':
        abort(403, 'Buka dashboard lokal untuk menjalankan tindakan ini.')


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(409)
@app.errorhandler(413)
def client_error(error):
    return jsonify(error=error.description), error.code


def store():
    return database(app.config['DATABASE'])


def payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, 'Data permintaan tidak valid.')
    return data


@app.get('/')
def home():
    return render_template('index.html', sources=sorted(SOURCES, key=lambda s: s.name.lower()),
                           intervals=schedule.INTERVALS,
                           protocols=PROTOCOLS, check_url=CHECK_URL, providers=reports.REPORTS,
                           mcp_config={'mcpServers': {'proxy-tools': {
                               'command': sys.executable,
                               'args': [str(Path(__file__).with_name('proxy_mcp.py').resolve()),
                                        '--db', str(Path(app.config['DATABASE']).resolve())]
                           }}})


@app.post('/api/favorite')
def set_favorite():
    data = payload()
    url = data.get('url')
    if not isinstance(url, str) or not isinstance(data.get('favorite'), bool):
        abort(400, 'Favorit tidak valid.')
    with store() as db:
        if data['favorite']:
            db.execute('INSERT OR IGNORE INTO favorite SELECT url FROM proxy WHERE url=?', (url,))
        else:
            db.execute('DELETE FROM favorite WHERE url=?', (url,))
    return jsonify(ok=True)


@app.post('/api/reports')
def update_reports():
    return jsonify(start_reports()), 202


def start_reports(automatic=False):
    def download(name):
        try:
            return name, reports.download_report(name, jobs.cancel), None
        except Exception as error:
            return name, [], f'{name} · {str(error)[:160]}'

    def run():
        updates = {}
        for batch in completed_batches(reports.REPORTS, 3, download, jobs.cancel):
            for name, rows, error in batch:
                updates[name] = (rows, error)
                jobs.progress(done=1, error=error)
        if not jobs.cancel.is_set():
            with store() as db:
                reports.replace_reports(db, updates)

    return jobs.start('reports', len(reports.REPORTS), run, automatic)


@app.route('/api/schedule', methods=['GET', 'POST'])
def update_settings():
    with store() as db:
        if request.method == 'POST':
            try:
                schedule.configure(db, payload())
            except ValueError as error:
                abort(400, str(error))
        return jsonify(schedule.settings(db))


@app.get('/api/sources')
def source_summary():
    with store() as db:
        return jsonify({row['name']: row for row in source_stats(db)})


@app.get('/api/job')
def job_status():
    return jsonify(jobs.snapshot()), 200, {'X-Proxy-Tools': '1'}


@app.get('/api/proxies')
def list_proxies():
    cutoff = reports.cutoff()
    table, where, args, order = selection(request.args, cutoff)
    size = number(request.args, 'size', 25, 10, 100)
    with store() as db:
        db.execute('BEGIN')
        counts = dict(db.execute('SELECT status, count(*) FROM proxy GROUP BY status').fetchall())
        if where or table != 'proxy':
            total = db.execute('SELECT count(*) FROM ' + table + where, args).fetchone()[0]
        else:
            total = sum(counts.values())
        pages = max(1, (total + size - 1) // size)
        page = number(request.args, 'page', 1, 1, pages)
        rows = [dict(row) for row in proxy_rows(db, table, where, [*args, size, (page - 1) * size],
                                                f' ORDER BY {order} LIMIT ? OFFSET ?')]
        report_counts = {}
        countries = {}
        if table != 'proxy':
            for country, status, n in db.execute('SELECT country, local_status, count(*) FROM ' +
                    REPORT_VIEW + ' GROUP BY country, local_status', (cutoff, cutoff)):
                report_counts[status] = report_counts.get(status, 0) + n
                if not request.args.get('local') or request.args['local'] == status:
                    countries[country] = countries.get(country, 0) + n
            matched = sum(report_counts.values())
        else:
            matched = db.execute('SELECT count(*) FROM published WHERE checked_at >= ?', (cutoff,)).fetchone()[0]
        countries.pop(None, None)
        favorite_count = db.execute('SELECT count(*) FROM favorite').fetchone()[0]
        synced = db.execute('SELECT max(fetched_at) FROM report_sync WHERE error IS NULL').fetchone()[0]
    return jsonify(rows=rows, counts=counts, page=page, pages=pages, total=total, job=jobs.snapshot(),
                   matched=matched, report_counts=report_counts, countries=countries, favorites=favorite_count, synced=synced)


@app.post('/api/import')
def import_proxies():
    if request.mimetype == 'multipart/form-data':
        request.max_content_length = transfers.UPLOAD_LIMIT + 65536
        upload = request.files.get('file')
        if not upload or not upload.filename:
            abort(400, 'Pilih berkas yang ingin diimpor.')
        stream = upload.stream
        kind = Path(upload.filename).suffix[1:].lower()
        if stream.seek(0, 2) > transfers.UPLOAD_LIMIT:
            abort(413, 'Ukuran berkas maksimum 512 MiB.')
        stream.seek(0)
        protocol = request.form.get('protocol', 'http')
    else:
        data = payload()
        content = data.get('text')
        protocol = data.get('protocol', 'http')
        if not isinstance(content, str):
            abort(400, 'Daftar tidak valid.')
        if len(content.encode('utf-8')) > MAX_LIST:
            abort(413, 'Teks maksimum 8 MiB. Gunakan unggahan untuk berkas lebih besar.')
        stream = io.BytesIO(content.encode('utf-8'))
        kind = 'auto'
    if protocol not in PROTOCOLS:
        abort(400, 'Protokol tidak valid.')
    try:
        with store() as db:
            result = transfers.import_entries(db, stream, kind, protocol)
            if result['added']:
                reports.match_collection(db)
    except (ValueError, csv.Error, ijson.JSONError, RecursionError, OverflowError):
        abort(400, 'Periksa format UTF-8, struktur berkas, IP publik, dan port.')
    return jsonify(result)


@app.post('/api/pool/key')
def pool_key():
    data = payload()
    with store() as db:
        token = pool.key(db, renew=data.get('renew') is True)
    return jsonify(configured=bool(token), token=token if data.get('copy') is True else None), 200, {'Cache-Control': 'no-store'}


@app.get('/api/v1/pool')
@app.post('/api/pool/list')
def list_pool():
    with store() as db:
        return jsonify(members=pool.members(db)), 200, {'Cache-Control': 'no-store'}


@app.post('/api/pool/add')
def add_pool_member():
    try:
        url, protocol = pool.normalize(payload().get('url'))
    except ValueError:
        abort(400, 'Masukkan skema, IP privat atau loopback dan port tanpa kata sandi.')
    with store() as db:
        result = db.execute('INSERT OR IGNORE INTO pool_member(url,protocol) VALUES (?,?)', (url, protocol))
        if not result.rowcount:
            abort(409, 'Alamat sudah ada di pool.')
    return jsonify(ok=True), 201


@app.post('/api/pool/check')
def check_pool():
    with store() as db:
        members = db.execute('SELECT id, url FROM pool_member WHERE enabled=1 ORDER BY id').fetchall()
    if not members:
        abort(400, 'Tambahkan atau aktifkan anggota pool untuk memulai.')

    def measure(member):
        member_id, address = member
        try:
            url, _ = pool.normalize(address)
        except ValueError:
            return ('failed', None, None, 'Alamat pool tidak valid.', timestamp(), member_id)
        return (*check_proxy(url, 6, jobs.cancel)[:-1], member_id)

    def run():
        for batch in completed_batches(members, 4, measure, jobs.cancel):
            with store() as db:
                pool.save_checks(db, batch)
            jobs.progress(done=len(batch), active=sum(result[0] == 'active' for result in batch))

    return jsonify(jobs.start('pool-check', len(members), run)), 202


@app.post('/api/pool/<int:member_id>')
def edit_pool_member(member_id):
    data = payload()
    with store() as db:
        if data.get('remove') is True:
            db.execute('DELETE FROM pool_check WHERE member_id=?', (member_id,))
            change = db.execute('DELETE FROM pool_member WHERE id=?', (member_id,))
        elif isinstance(data.get('enabled'), bool):
            change = db.execute('UPDATE pool_member SET enabled=? WHERE id=?', (data['enabled'], member_id))
        else:
            abort(400, 'Pilih jeda, lanjutkan, atau hapus.')
        if not change.rowcount:
            abort(409, 'Alamat sudah dihapus. Muat ulang pool.')
    return jsonify(ok=True)


@app.post('/api/v1/pool/next')
@app.post('/api/pool/next')
def next_member():
    data = payload() if request.content_length else {}
    protocol = data.get('protocol', '')
    if protocol not in ('', *PROTOCOLS):
        abort(400, 'Protokol tidak valid.')
    with store() as db:
        member = pool.rotate(db, protocol)
    if not member:
        abort(409, 'Tidak ada anggota pool yang cocok dan lolos uji terakhir. Jalankan Cek otomatis untuk memperbarui hasil.')
    return jsonify(member), 200, {'Cache-Control': 'no-store'}


@app.post('/api/collect')
def collect():
    names = payload().get('sources')
    if not isinstance(names, list):
        abort(400, 'Pilih minimal satu sumber.')
    return jsonify(start_collect(names)), 202


def start_collect(names, automatic=False):
    feeds = [(source, url, protocol) for source in SOURCES if source.name in names
             for url, protocol in source.feeds]
    if not feeds:
        abort(400, 'Pilih minimal satu sumber.')

    def download(feed):
        source, url, protocol = feed
        try:
            return source.name, url, fetch_feed(url, protocol, jobs.cancel, source.layout), None
        except Exception as error:
            return source.name, url, [], f'{source.name} · {url.rsplit("/", 1)[-1]} · {str(error)[:180]}'

    def run():
        for batch in completed_batches(feeds, 4, download, jobs.cancel):
            for name, url, entries, error in batch:
                if jobs.cancel.is_set():
                    break
                with store() as db:
                    added = save_entries(db, entries, name)
                    db.execute('INSERT OR REPLACE INTO feed VALUES (?, ?, ?, ?, ?)',
                               (url, name, timestamp(), len(entries), error))
                jobs.progress(done=1, added=added, error=error)
        with store() as db:
            reports.match_collection(db)

    return jobs.start('collect', len(feeds), run, automatic)


@app.post('/api/check')
def check():
    data = payload()
    if data.get('status') == 'reported':
        abort(400, 'Pilih satu alamat dari laporan.')
    _, where, args, order = selection(data)
    timeout = number(data, 'timeout', 6, 2, 25)
    workers = number(data, 'workers', 8, 1, 24)
    if data.get('url'):
        limit = 1
    else:
        limit = number(data, 'limit', 25, 1, 100)
        where += (' AND ' if where else ' WHERE ') + """status = 'pending'
            AND url IN (SELECT url FROM published WHERE checked_at >= ?)"""
        args.append(reports.cutoff())
        order = '(SELECT checked_at FROM published WHERE published.url = proxy.url) DESC, url'
    query = 'SELECT url FROM proxy' + where + f' ORDER BY {order} LIMIT ?'
    args.append(limit)
    with store() as db:
        urls = [row[0] for row in db.execute(query, args)]
    if not urls:
        if data.get('url'):
            abort(400, 'Alamat proxy tidak ditemukan.')
        abort(400, 'Tidak ada proxy yang belum diuji dengan laporan penyedia 24 jam terakhir pada filter ini.')

    def run():
        for batch in completed_batches(urls, workers, lambda url: check_proxy(url, timeout, jobs.cancel),
                                       jobs.cancel):
            with store() as db:
                db.executemany('''UPDATE proxy SET status=?, latency_ms=?, exit_ip=?, error=?, checked_at=?
                                  WHERE url=?''', batch)
            jobs.progress(done=len(batch), active=sum(result[0] == 'active' for result in batch))

    return jsonify(jobs.start('check', len(urls), run)), 202


@app.post('/api/stop')
def stop():
    jobs.stop()
    return jsonify(ok=True)


@app.get('/api/export/<format>')
def export(format):
    if format not in transfers.MIMES:
        abort(404)
    table, where, args, order = selection(request.args)

    def generate():
        with store() as db:
            if format == 'txt':
                for row in db.execute('SELECT url FROM ' + table + where + f' ORDER BY {order}', args):
                    yield row['url'] + '\n'
                return
            rows = proxy_rows(db, table, where, args, f' ORDER BY {order}')
            yield from transfers.export_rows(rows, format, table != 'proxy', table == ACTIVE_REPORT_VIEW)

    filename = {'active': 'aktif-lokal', 'reported': 'laporan-penyedia'}.get(request.args.get('status'), 'proxies')
    if table == ACTIVE_REPORT_VIEW:
        filename = 'aktif-dari-laporan'
    return Response(stream_with_context(generate()), mimetype=transfers.MIMES[format],
                    headers={'Content-Disposition': f'attachment; filename="{filename}.{format}"'})


@app.get('/api/export/pool/<format>')
def export_pool(format):
    if format not in transfers.MIMES:
        abort(404)
    active_only = request.args.get('scope') != 'all'
    with store() as db:
        members = pool.members(db, ready_only=active_only)
    fields = ('url', 'protocol', 'enabled', 'check_status', 'latency_ms', 'exit_ip', 'checked_at', 'check_error')
    filename = 'pool-aktif' if active_only else 'pool-semua'
    return Response(transfers.export_rows(members, format, fields=fields), mimetype=transfers.MIMES[format],
                    headers={'Content-Disposition': f'attachment; filename="{filename}.{format}"',
                             'Cache-Control': 'no-store'})


def dashboard_running(port):
    connection = HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        connection.request('GET', '/api/job')
        response = connection.getresponse()
        return response.status == 200 and response.getheader('X-Proxy-Tools') == '1'
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def run_due_update():
    if jobs.snapshot()['status'] in ('running', 'stopping'):
        return
    with store() as db:
        kind = schedule.due(db)
    if kind == 'collect':
        return start_collect({source.name for source in SOURCES}, automatic=True)
    if kind == 'reports':
        return start_reports(automatic=True)


def scheduler_loop(shutdown):
    while not shutdown.is_set():
        try:
            run_due_update()
        except Exception:
            app.logger.exception('Scheduled update failed')
        shutdown.wait(15)


def main():
    parser = argparse.ArgumentParser(description='Dashboard lokal Proxy Tools')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--db', type=Path, default=Path(__file__).resolve().parent / 'data' / 'proxies.sqlite3')
    parser.add_argument('--open', action='store_true', help='Buka dashboard di browser')
    options = parser.parse_args()
    options.db.parent.mkdir(parents=True, exist_ok=True)
    app.config['DATABASE'] = options.db
    with store() as db:
        db.executescript(SCHEMA)
        db.execute('INSERT OR IGNORE INTO pool_auth VALUES (1, ?)', (secrets.token_urlsafe(32),))
    try:
        server = create_server(app, host='127.0.0.1', port=options.port, threads=6)
    except OSError:
        if options.open and dashboard_running(options.port):
            webbrowser.open(f'http://127.0.0.1:{options.port}')
            return
        raise
    url = f'http://127.0.0.1:{server.effective_port}'
    with store() as db:
        schedule.initialize(db)
    shutdown = Event()
    scheduler = Thread(target=scheduler_loop, args=(shutdown,), daemon=True)
    scheduler.start()
    print(f'Proxy Tools · {url}   |   Ctrl+C untuk berhenti', flush=True)
    if options.open:
        timer = Timer(0.25, webbrowser.open, args=[url])
        timer.daemon = True
        timer.start()
    try:
        server.run()
    finally:
        shutdown.set()
        scheduler.join(timeout=2)
        jobs.stop()


if __name__ == '__main__':
    main()
