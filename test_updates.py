"""Offline regression tests for the 24-hour report view and scheduled updates."""
import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import app
from proxies import Source


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(app.app.config, DATABASE=Path(temp.name) / 'test.db', TESTING=True))
        self.enterContext(patch.object(app, 'jobs', app.Jobs()))
        with app.store() as db:
            db.executescript(app.SCHEMA)
            app.schedule.initialize(db)
        self.client = app.app.test_client()
        self.headers = {'X-Proxy-Tools': '1'}

    def test_active_report_and_exports_use_local_measurements(self):
        now, old = app.timestamp(), '2000-01-01T00:00:00+00:00'
        entries = [('active', 480, now, now), ('active', 230, now, now), ('failed', None, now, now),
                   ('pending', None, None, now), ('active', 1, old, now), ('active', 2, now, old)]
        with app.store() as db:
            for i, (status, latency, checked, published) in enumerate(entries):
                url = f'http://192.0.2.{i + 1}:8000'
                app.save_entries(db, [(url, 'http')], 'Test')
                db.execute('UPDATE proxy SET status=?, latency_ms=?, checked_at=? WHERE url=?',
                           (status, latency, checked, url))
                db.execute('INSERT INTO published VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                           (url, 'Test', 'ID', 10+i, published, 99, 'publication', 1))
        query = '?status=reported&local=active'
        result = self.client.get('/api/proxies' + query).json
        self.assertEqual(result['matched'], 5)
        self.assertEqual(result['report_counts'], {'active': 2, 'failed': 1, 'pending': 2})
        self.assertEqual([row['latency_ms'] for row in result['rows']], [230, 480])
        self.assertEqual(self.client.get('/api/proxies' + query + '&max_latency=300').json['total'], 1)
        for kind in app.transfers.MIMES:
            response = self.client.get('/api/export/' + kind + query)
            data = response.get_data(as_text=True)
            self.assertLess(data.index('192.0.2.2'), data.index('192.0.2.1'))
            self.assertEqual(data.count('192.0.2.'), 2)
            if kind == 'csv':
                row = next(csv.DictReader(io.StringIO(data)))
                self.assertEqual((row['latency_ms'], row['provider_latency_ms']), ('230', '11.0'))

    def test_schedule_persists_and_rejects_invalid_intervals(self):
        route = '/api/schedule'
        before = self.client.get(route).json
        data = {'collect': 0, 'reports': 60}
        self.assertEqual(self.client.post(route, json=data).status_code, 403)
        self.assertEqual(self.client.post(route, headers=self.headers, json=data).status_code, 200)
        with app.store() as db:
            app.schedule.initialize(db)
        after = self.client.get(route).json
        self.assertIsNone(after['collect']['next_run'])
        self.assertEqual(after['reports'], before['reports'])
        for wrong in [{}, {'collect': 1, 'reports': 60}, {'collect': 60, 'reports': False}]:
            self.assertEqual(self.client.post(route, headers=self.headers, json=wrong).status_code, 400)
        self.assertEqual(self.client.get(route).json, after)

    def wait_job(self):
        deadline = time.monotonic() + 5
        while app.jobs.snapshot()['status'] in ('running', 'stopping'):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)

    def test_overdue_jobs_queue_once_and_preserve_partial_results(self):
        url = 'http://192.0.2.8:8000'
        source = Source('Demo', 'test', (('test', 'http'),))
        self.enterContext(patch.object(app, 'SOURCES', [source]))
        self.enterContext(patch.object(app.reports, 'REPORTS', ['Example', 'Unavailable']))
        self.enterContext(patch.object(app, 'fetch_feed', return_value=[(url, 'http')]))

        def download(name, cancel):
            if name == 'Unavailable':
                raise OSError('offline')
            return [(url, 'ID', 345, app.timestamp(), 98, 'publication')]

        self.enterContext(patch.object(app.reports, 'download_report', download))
        with app.store() as db:
            db.execute("UPDATE update_schedule SET next_run='2000-01-01'")
        gate = app.Event()
        app.jobs.start('manual', 1, lambda: gate.wait(3))
        self.assertIsNone(app.run_due_update())
        gate.set()
        self.wait_job()
        for kind in ['collect', 'reports']:
            job = app.run_due_update()
            self.assertEqual(job['kind'], kind)
            self.assertTrue(job['automatic'])
            self.wait_job()
        self.assertIsNone(app.run_due_update())
        settings = self.client.get('/api/schedule').json
        self.assertEqual(settings['reports']['result'], 'partial')
        self.assertEqual(settings['collect']['result'], 'finished')
        self.assertEqual(self.client.get('/api/proxies?status=reported').json['report_counts'], {'pending': 1})


if __name__ == '__main__':
    unittest.main()
