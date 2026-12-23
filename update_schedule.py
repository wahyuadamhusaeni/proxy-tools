"""Persistent intervals for refreshing the configured feeds and provider reports."""
from datetime import datetime, timedelta, timezone

INTERVALS = {
    'collect': (0, 60, 180, 360, 720, 1440),
    'reports': (0, 15, 30, 60, 120, 360, 720, 1440),
}
DEFAULTS = {'collect': 360, 'reports': 60}

SCHEMA = """
CREATE TABLE IF NOT EXISTS update_schedule (
    kind TEXT PRIMARY KEY, minutes INTEGER NOT NULL,
    next_run TEXT, last_run TEXT, result TEXT
);
"""


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def next_run(start, minutes):
    return (start + timedelta(minutes=minutes)).isoformat() if minutes else None


def initialize(db):
    start = now()
    for kind, minutes in DEFAULTS.items():
        db.execute('INSERT OR IGNORE INTO update_schedule(kind, minutes, next_run) VALUES (?, ?, ?)',
                   (kind, minutes, next_run(start, minutes)))
    db.execute("UPDATE update_schedule SET result='stopped' WHERE result='running'")


def configure(db, values):
    if values.keys() != INTERVALS.keys() or any(
            type(value) is not int or value not in INTERVALS[key] for key, value in values.items()):
        raise ValueError('Pilih interval yang tersedia untuk sumber dan laporan.')
    start = now()
    for kind, minutes in values.items():
        db.execute('UPDATE update_schedule SET minutes=?, next_run=? WHERE kind=? AND minutes<>?',
                   (minutes, next_run(start, minutes), kind, minutes))


def settings(db):
    return {row['kind']: dict(row) for row in db.execute('SELECT * FROM update_schedule')}


def due(db):
    row = db.execute('''SELECT kind FROM update_schedule WHERE next_run <= ? AND minutes > 0
                        ORDER BY next_run, kind LIMIT 1''', (now().isoformat(),)).fetchone()
    return row[0] if row else None


def claim(db, kind):
    # Recheck after acquiring the job slot in case the user changed the interval.
    start = now()
    db.execute('BEGIN IMMEDIATE')
    row = db.execute('SELECT minutes FROM update_schedule WHERE kind=? AND next_run<=? AND minutes>0',
                     (kind, start.isoformat())).fetchone()
    if not row:
        return False
    db.execute("""UPDATE update_schedule SET next_run=?, last_run=?, result='running' WHERE kind=?""",
               (next_run(start, row[0]), start.isoformat(), kind))
    return True


def finish(db, kind, result):
    db.execute('UPDATE update_schedule SET result=? WHERE kind=?', (result, kind))
