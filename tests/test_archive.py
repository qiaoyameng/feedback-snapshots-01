import datetime as dt
import os
import shutil
import tempfile
import unittest
from unittest import mock

from prometheus_client import archive
from prometheus_client.archive import Archive, ReportArchive

DAY_1 = '2026-01-05'
DAY_2 = '2026-01-06'
DAY_3 = '2026-01-12'


def epoch(day, hour=0, minute=0):
    """Unix time for a local calendar time, matching archive.day_of."""
    return dt.datetime(int(day[:4]), int(day[5:7]), int(day[8:10]),
                       hour, minute).timestamp()


def exposition(values, timestamp):
    lines = ['# TYPE cpu gauge']
    for station, value in values.items():
        lines.append(f'cpu{{station="{station}"}} {value} {int(timestamp * 1000)}')
    return ('\n'.join(lines) + '\n').encode('utf-8')


class TestArchiveIntake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.archive = Archive(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_same_bytes_resent_is_a_duplicate(self):
        first = self.archive.ingest(b'a', 'station-a/x.prom', batch_id='batch-a')
        again = self.archive.ingest(b'a', 'station-a/x.prom', batch_id='batch-a')
        self.assertEqual('new', first.status)
        self.assertEqual('duplicate', again.status)
        self.assertEqual(first.content_hash, again.content_hash)
        self.assertEqual(['station-a/x.prom'], self.archive.batch('batch-a')['source_names'])

    def test_same_file_name_from_another_station_is_a_different_batch(self):
        a = self.archive.ingest(b'a', 'station-a/x.prom')
        b = self.archive.ingest(b'b', 'station-b/x.prom')
        self.assertEqual('new', a.status)
        self.assertEqual('new', b.status)
        self.assertEqual('station-a/x.prom', a.batch_id)
        self.assertEqual('station-b/x.prom', b.batch_id)
        self.assertEqual('ca9781', a.content_hash[:6])
        self.assertNotEqual(a.content_hash, b.content_hash)

    def test_same_batch_different_text_stays_pending_until_approved(self):
        original = self.archive.ingest(b'a', 'station-a/x.prom', batch_id='batch-a')
        correction = self.archive.ingest(b'b', 'station-a/x.prom', batch_id='batch-a')
        self.assertEqual('conflict', correction.status)
        record = self.archive.batch('batch-a')
        self.assertEqual(original.content_hash, record['content'])
        self.assertEqual(correction.content_hash, record['pending']['content_hash'])
        self.assertEqual([original.content_hash, correction.content_hash], record['received'])

        self.archive.approve_correction('batch-a')
        record = self.archive.batch('batch-a')
        self.assertEqual(correction.content_hash, record['content'])
        self.assertEqual([correction.content_hash], record['corrections'])
        self.assertIsNone(record['pending'])

    def test_resent_pending_correction_is_not_queued_twice(self):
        self.archive.ingest(b'a', 'station-a/x.prom', batch_id='batch-a')
        first = self.archive.ingest(b'b', 'station-a/x.prom', batch_id='batch-a')
        again = self.archive.ingest(b'b', 'station-a/x.prom', batch_id='batch-a')
        self.assertEqual('conflict', again.status)
        self.assertEqual([first.content_hash],
                         [self.archive.batch('batch-a')['pending']['content_hash']])

    def test_resent_approved_correction_is_a_duplicate(self):
        self.archive.ingest(b'a', 'station-a/x.prom', batch_id='batch-a')
        correction = self.archive.ingest(b'b', 'station-a/x.prom', batch_id='batch-a')
        self.archive.approve_correction('batch-a')
        again = self.archive.ingest(b'b', 'station-a/x.prom', batch_id='batch-a')
        self.assertEqual('duplicate', again.status)
        self.assertEqual(correction.content_hash, again.content_hash)


class TestReportLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.archive = Archive(self.tmp)
        self.reports = ReportArchive(self.archive)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _ingest(self, batch_id, day, station='s1', value=1.0, received_day=DAY_1):
        return self.archive.ingest(
            exposition({station: value}, epoch(day, 23, 50)),
            f'{station}/x.prom', batch_id=batch_id,
            received_at=epoch(received_day, 12),
        )

    def _sampling(self, day, hour=23, minute=50):
        return {'cpu': {'basis': 'verified', 'timestamp': epoch(day, hour, minute)}}

    def test_revision_records_source_basis_and_citation(self):
        receipt = self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        body = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                          issued_at='2026-01-06T01:00:00Z')
        self.assertEqual(1, body['revision'])
        self.assertEqual('2026-01-06T01:00:00Z', body['issued_at'])
        self.assertEqual(sampling, body['sampling'])
        self.assertEqual(receipt.content_hash, body['inputs'][0]['content_hash'])
        self.assertEqual({'batches': 1, 'confirmed_samples': 1}, body['denominator'])
        stat = body['statistics']['cpu']
        self.assertEqual(1.0, stat['value'])
        self.assertEqual(1, stat['denominator'])
        self.assertIn(f'b1#sha256:{receipt.content_hash}/s1/x.prom', stat['citations'])

    def test_retry_stops_before_revision_does_not_double_count(self):
        self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        with mock.patch.object(archive, 'atomic_write', side_effect=OSError('crash')):
            with self.assertRaises(OSError):
                self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-06T01:00:00Z')
        self.assertIsNone(self.reports.current(DAY_1))

        body = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                          issued_at='2026-01-06T01:00:00Z')
        self.assertEqual(1, body['revision'])
        self.assertEqual(1.0, body['statistics']['cpu']['value'])
        self.assertEqual(1, body['statistics']['cpu']['samples'])

    def test_retry_reuses_draft_when_only_the_issue_time_changes(self):
        self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        real_write = archive.atomic_write

        def fail_after_draft(path, data):
            if os.path.basename(path).startswith('0001'):
                raise OSError('crash after draft, before revision')
            return real_write(path, data)

        with mock.patch.object(archive, 'atomic_write', side_effect=fail_after_draft):
            with self.assertRaises(OSError):
                self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-06T01:00:00Z')
        body = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                          issued_at='2026-01-06T02:00:00Z')
        self.assertEqual('2026-01-06T01:00:00Z', body['issued_at'])
        self.assertEqual(1, body['revision'])

    def test_retry_after_orphan_revision_reuses_the_same_signature(self):
        self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        real_write = archive.atomic_write

        def fail_before_index(path, data):
            if os.path.basename(path) == archive.INDEX_NAME:
                raise OSError('crash after revision, before index')
            return real_write(path, data)

        with mock.patch.object(archive, 'atomic_write', side_effect=fail_before_index):
            with self.assertRaises(OSError):
                self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-06T01:00:00Z')
        self.assertIsNone(self.reports.current(DAY_1))
        self.assertTrue(os.path.exists(self.reports._revision_path(DAY_1, 1)))

        body = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                          issued_at='2026-01-06T02:00:00Z')
        self.assertEqual(1, body['revision'])
        self.assertEqual('2026-01-06T01:00:00Z', body['issued_at'])
        self.assertEqual(1.0, body['statistics']['cpu']['value'])

    def test_identical_snapshot_does_not_create_a_new_revision(self):
        self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        first = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-06T01:00:00Z')
        second = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                            issued_at='2026-01-06T02:00:00Z')
        self.assertEqual(first['revision'], second['revision'])
        self.assertEqual(1, len(self.reports.revisions(DAY_1)))

    def test_old_revision_reopens_after_an_approved_correction(self):
        self._ingest('b1', DAY_1, value=1.0)
        sampling = self._sampling(DAY_1)
        old = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                         issued_at='2026-01-06T01:00:00Z')

        revised = self.archive.ingest(exposition({'s1': 9.0}, epoch(DAY_1, 23, 50)),
                                      's1/x.prom', batch_id='b1')
        self.assertEqual('conflict', revised.status)
        self.archive.approve_correction('b1')
        new = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                         issued_at='2026-01-06T03:00:00Z')

        self.assertEqual(2, new['revision'])
        self.assertEqual(9.0, new['statistics']['cpu']['value'])
        self.assertEqual(1.0, new['delta']['cpu']['before'])
        self.assertEqual(9.0, new['delta']['cpu']['after'])
        reopened, contents = self.reports.reopen(DAY_1, 1)
        self.assertEqual(1.0, reopened['statistics']['cpu']['value'])
        self.assertIn(f"b1:{old['inputs'][0]['content_hash']}", contents)
        new_contents = self.reports.reopen(DAY_1, 2)[1]
        self.assertIn(f"b1:{revised.content_hash}", new_contents)

    def test_unapproved_correction_is_reported_but_does_not_change_the_revision(self):
        self._ingest('b1', DAY_1, value=1.0)
        sampling = self._sampling(DAY_1)
        self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                   issued_at='2026-01-06T01:00:00Z')
        revised = self.archive.ingest(exposition({'s1': 9.0}, epoch(DAY_1, 23, 50)),
                                      's1/x.prom', batch_id='b1')
        retry = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-06T02:00:00Z')
        self.assertEqual(1, retry['revision'])
        self.assertEqual(1.0, retry['statistics']['cpu']['value'])
        pending = self.reports.pending_corrections(DAY_1)
        self.assertEqual(revised.content_hash, pending[0]['content_hash'])
        self.assertFalse(pending[0]['approved'])

    def test_late_approval_survives_a_later_snapshot_that_omits_it(self):
        self._ingest('b1', DAY_1, received_day=DAY_2)
        sampling = self._sampling(DAY_1)
        approved = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                              approved_late=['b1'],
                                              issued_at='2026-01-07T01:00:00Z')
        self.assertEqual(1.0, approved['statistics']['cpu']['value'])
        retry = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-07T02:00:00Z')
        self.assertEqual(1, retry['revision'])
        self.assertEqual(1.0, retry['statistics']['cpu']['value'])
        self.assertEqual(['b1'], retry['approved_late'])

    def test_scrape_only_sample_is_pending_and_not_on_a_business_day(self):
        self._ingest('b1', DAY_1)
        body = self.reports.take_snapshot(DAY_1, ['b1'],
                                          sampling={'cpu': {'basis': 'scrape_only'}},
                                          issued_at='2026-01-06T01:00:00Z')
        self.assertNotIn('cpu', body['statistics'])
        self.assertEqual('scrape_only', body['pending'][0]['basis'])
        self.assertIn('unverified', body['pending'][0]['reason'])

    def test_late_sample_needs_approval_and_counts_only_on_its_own_day(self):
        self._ingest('b1', DAY_1, received_day=DAY_2)
        sampling = self._sampling(DAY_1)
        unapproved = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                                issued_at='2026-01-07T01:00:00Z')
        self.assertNotIn('cpu', unapproved['statistics'])
        self.assertEqual(DAY_1, unapproved['pending'][0]['provisional_day'])

        approved = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                              approved_late=['b1'],
                                              issued_at='2026-01-07T01:00:00Z')
        self.assertEqual(1.0, approved['statistics']['cpu']['value'])
        self.assertEqual([], approved['pending'])

        arrival_day = self.reports.take_snapshot(DAY_2, ['b1'], sampling=sampling,
                                                 approved_late=['b1'],
                                                 issued_at='2026-01-07T01:00:00Z')
        self.assertNotIn('cpu', arrival_day['statistics'])
        self.assertEqual(DAY_1, arrival_day['pending'][0]['provisional_day'])

    def test_late_sample_actually_captured_at_2350_and_filed_at_0100(self):
        self._ingest('b1', DAY_1, received_day=DAY_2)
        sampling = {'cpu': {'basis': 'verified', 'timestamp': epoch(DAY_1, 23, 50)}}
        body = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                          approved_late=['b1'],
                                          issued_at='2026-01-06T01:00:00Z')
        self.assertEqual(DAY_1, body['day'])
        self.assertEqual(1.0, body['statistics']['cpu']['value'])

    def test_new_supplement_changes_only_its_own_day(self):
        self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                   issued_at='2026-01-06T01:00:00Z')
        other = self.reports.take_snapshot(DAY_2, ['b1'], sampling=sampling,
                                           issued_at='2026-01-07T01:00:00Z')
        self.assertEqual(1, other['revision'])
        self.assertNotIn('cpu', other['statistics'])
        day_2_dir_before = set(os.listdir(self.reports._day_dir(DAY_2)))

        self._ingest('b2', DAY_1, station='s2', value=2.0)
        second = self.reports.take_snapshot(DAY_1, ['b1', 'b2'], sampling=sampling,
                                            issued_at='2026-01-06T02:00:00Z')
        self.assertEqual(2, second['revision'])
        self.assertEqual({'cpu'}, set(second['delta']))
        self.assertEqual(1.0, second['delta']['cpu']['before'])
        self.assertEqual(3.0, second['delta']['cpu']['after'])
        self.assertEqual(day_2_dir_before, set(os.listdir(self.reports._day_dir(DAY_2))))

    def test_replay_of_whole_archive_does_not_touch_unrelated_days(self):
        self._ingest('b1', DAY_1)
        sampling = self._sampling(DAY_1)
        first = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                           issued_at='2026-01-06T01:00:00Z')
        self.reports.take_snapshot(DAY_3, ['b1'], sampling=self._sampling(DAY_3),
                                   issued_at='2026-01-13T01:00:00Z')

        week_one = self.reports.days(week='2026-W02')
        self.assertEqual([DAY_1], week_one)
        day_1_files = {name: os.stat(os.path.join(self.reports._day_dir(DAY_1), name)).st_mtime_ns
                       for name in os.listdir(self.reports._day_dir(DAY_1))}

        self._ingest('b2', DAY_1, station='s2', value=2.0)
        second = self.reports.take_snapshot(DAY_1, ['b1', 'b2'], sampling=sampling,
                                            issued_at='2026-01-06T02:00:00Z')
        diff = archive.replay_changes(first, second)
        self.assertEqual({'cpu'}, set(diff['changed']))
        self.assertEqual(1.0, diff['changed']['cpu']['before'])
        self.assertEqual(3.0, diff['changed']['cpu']['after'])
        self.assertEqual({'1->2'}, set(self.reports.replay(DAY_1)))

        unchanged = [name for name in day_1_files
                     if name != archive.INDEX_NAME and not name.startswith('0002')]
        for name in unchanged:
            self.assertEqual(day_1_files[name],
                             os.stat(os.path.join(self.reports._day_dir(DAY_1), name)).st_mtime_ns)


class TestRevisionIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.archive = Archive(self.tmp)
        self.reports = ReportArchive(self.archive)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_tampered_revision_is_rejected(self):
        self.archive.ingest(exposition({'s1': 1.0}, epoch(DAY_1, 23, 50)),
                            's1/x.prom', batch_id='b1', received_at=epoch(DAY_1, 12))
        sampling = {'cpu': {'basis': 'verified', 'timestamp': epoch(DAY_1, 23, 50)}}
        body = self.reports.take_snapshot(DAY_1, ['b1'], sampling=sampling,
                                          issued_at='2026-01-06T01:00:00Z')
        body['statistics']['cpu']['value'] = 99.0
        path = self.reports._revision_path(DAY_1, 1)
        archive.atomic_write(path, archive.canonical(body))
        with self.assertRaises(ValueError):
            self.reports.revision(DAY_1, 1)


if __name__ == '__main__':
    unittest.main()
