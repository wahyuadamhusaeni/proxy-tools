"""Streaming import and export of proxy addresses and measurement records."""
import csv
import io
import json
import re

import ijson

from proxies import PROTOCOLS, parse_list, timestamp


UPLOAD_LIMIT = 512 * 1024 * 1024
MIMES = {
    'txt': 'text/plain', 'csv': 'text/csv', 'tsv': 'text/tab-separated-values',
    'json': 'application/json', 'jsonl': 'application/x-ndjson',
}
FIELDS = ('url', 'protocol', 'status', 'latency_ms', 'exit_ip', 'checked_at', 'added_at', 'sources')
REPORT_FIELDS = ('provider', 'country', 'uptime', 'time_kind', 'reports', 'local_status')


def records(stream, kind):
    offset = 3 if stream.read(3) == b'\xef\xbb\xbf' else 0
    stream.seek(offset)
    sample = stream.read(4096).decode('utf-8', 'ignore').lstrip()
    stream.seek(offset)
    if kind == 'auto':
        header = sample.partition('\n')[0].strip().lower()
        if sample.startswith('{'):
            kind = 'jsonl' if re.search(r'}\s*\n\s*{', sample) else 'json'
        elif re.match(r'^\[\s*(?:[{"\]]|$)', sample):
            kind = 'json'
        elif re.match(r'^"?(url|ip|host|proxy|protocol)"?[,\t]', header):
            kind = 'tsv' if '\t' in header else 'csv'
        else:
            kind = 'txt'
    if kind == 'json' and sample.startswith('['):
        yield from ijson.items(stream, 'item')
        return
    if kind == 'json' and sample.startswith('{'):
        wrapper = next((prefix for prefix, event, _ in ijson.parse(stream)
                        if event == 'start_array' and prefix in ('data', 'rows', 'proxies')), None)
        stream.seek(offset)
        if wrapper:
            yield from ijson.items(stream, wrapper + '.item')
        else:
            yield json.load(stream)
        return
    lines = io.TextIOWrapper(stream, encoding='utf-8', newline='')
    if kind in ('csv', 'tsv'):
        reader = csv.DictReader(lines, delimiter=',' if kind == 'csv' else '\t', strict=True)
        for row in reader:
            yield {key.strip().lower(): value for key, value in row.items() if key}
    elif kind in ('jsonl', 'ndjson'):
        for line in lines:
            if line.strip():
                yield json.loads(line)
    elif kind == 'txt':
        for line in lines:
            for value in line.partition('#')[0].split(','):
                if value.strip():
                    yield value.strip()
    else:
        raise ValueError('Format tidak dikenali')


def address(record, default):
    if isinstance(record, str):
        return record, default
    if not isinstance(record, dict):
        return '', default
    protocol = record.get('protocol') or record.get('scheme') or default
    if not isinstance(protocol, str) or protocol.lower() not in PROTOCOLS:
        return '', default
    url = record.get('url') or record.get('proxy')
    if not url:
        host = record.get('ip') or record.get('host')
        port = record.get('port')
        if isinstance(host, str) and ':' in host and not host.startswith('['):
            host = f'[{host}]'
        url = f'{host}:{port}'
    return url if isinstance(url, str) else '', protocol.lower()


def import_entries(db, stream, kind, default):
    # Stage a file on this connection. Invalid JSON/CSV cannot leave a partial import.
    db.execute('CREATE TEMP TABLE incoming(url TEXT PRIMARY KEY, protocol TEXT) WITHOUT ROWID')
    skipped = received = 0
    for record in records(stream, kind):
        value, protocol = address(record, default)
        if len(value) > 150 or any(char in value for char in ',\r\n'):
            skipped += 1
            continue
        entries, _ = parse_list(value.strip(), protocol)
        if len(entries) != 1:
            skipped += 1
            continue
        db.execute('INSERT OR IGNORE INTO incoming VALUES (?,?)', entries[0])
        received += 1
    valid = db.execute('SELECT count(*) FROM incoming').fetchone()[0]
    if not valid:
        raise ValueError('Tidak ditemukan IP publik dan port yang valid.')
    added = db.execute("""INSERT OR IGNORE INTO proxy(url,protocol,added_at)
                          SELECT url,protocol,? FROM incoming""", (timestamp(),)).rowcount
    db.execute("INSERT OR IGNORE INTO origin SELECT url,'Impor' FROM incoming")
    return dict(added=added, valid=valid, skipped=skipped, duplicates=received-valid)


def export_rows(rows, kind, reported=False, local_measurement=False, *, fields=None):
    if kind == 'txt':
        for row in rows:
            yield row['url'] + '\n'
        return
    if kind in ('json', 'jsonl'):
        if kind == 'json':
            yield '[\n'
        for index, row in enumerate(rows):
            if index and kind == 'json':
                yield ',\n'
            yield json.dumps(dict(row), ensure_ascii=False) + ('\n' if kind == 'jsonl' else '')
        if kind == 'json':
            yield '\n]\n'
        return
    if fields is None:
        fields = FIELDS + (REPORT_FIELDS if reported else ())
    if local_measurement:
        fields += ('provider_latency_ms', 'provider_checked_at')
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=',' if kind == 'csv' else '\t')
    writer.writerow(fields)
    yield buffer.getvalue()
    for row in rows:
        buffer.seek(0)
        buffer.truncate()
        writer.writerow(row[field] for field in fields)
        yield buffer.getvalue()
