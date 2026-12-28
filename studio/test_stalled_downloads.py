import importlib.machinery
import importlib.util
import io
import json
import pathlib
import stat
import tempfile
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader('controller_stalled', str(pathlib.Path(__file__).with_name('media-server')))
spec = importlib.util.spec_from_loader(loader.name, loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)


class StalledDownloadsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name) / 'runtime'
        self.patcher = patch.object(m, 'ROOT', self.root)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.temp.cleanup()

    def test_progress_advances_only_on_new_downloaded_bytes_not_last_activity_noise(self):
        now = 1_800_000_000.0
        torrents = [{
            'hash': 'AAA111',
            'name': 'Stalled Movie',
            'state': 'stalledDL',
            'dlspeed': 0,
            'progress': 0.5,
            'completed': 500_000,
            'added_on': now - 100 * 3600,
            'last_activity': now - 10 * 3600,
        }]
        removed = []

        first = m.stalled_downloads_once(
            stall_hours=72,
            now=now,
            fetch_torrents=lambda: torrents,
            fetch_queue=lambda app: [{'id': 11, 'downloadId': 'AAA111', 'title': 'Stalled Movie'}] if app == 'radarr' else [],
            remove_queue=lambda app, ids: removed.append((app, ids)),
            log=False,
        )
        self.assertEqual(first['removed'], [])
        state_path = self.root / 'state/stalled-downloads.json'
        self.assertTrue(state_path.exists())
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
        saved = json.loads(state_path.read_text())
        self.assertEqual(saved['aaa111']['last_progress_at'], now - 10 * 3600)

        later = now + 63 * 3600
        noisy = [{**torrents[0], 'last_activity': later - 60}]
        second = m.stalled_downloads_once(
            stall_hours=72,
            now=later,
            fetch_torrents=lambda: noisy,
            fetch_queue=lambda app: [{'id': 11, 'downloadId': 'AAA111', 'title': 'Stalled Movie'}] if app == 'radarr' else [],
            remove_queue=lambda app, ids: removed.append((app, ids)),
            log=False,
        )
        self.assertEqual(removed, [('radarr', [11])])
        self.assertEqual(len(second['removed']), 1)
        self.assertEqual(second['removed'][0]['stalled_hours'], 73.0)
        self.assertNotIn('aaa111', json.loads(state_path.read_text()))

    def test_actual_byte_progress_resets_stall_timer(self):
        now = 1_800_000_000.0
        t = {
            'hash': 'bbb222',
            'name': 'Slow Movie',
            'state': 'stalledDL',
            'dlspeed': 0,
            'progress': 0.5,
            'completed': 500_000,
            'added_on': now - 70 * 3600,
            'last_activity': now - 70 * 3600,
        }
        removed = []
        queue = lambda app: [{'id': 22, 'downloadId': 'BBB222', 'title': 'Slow Movie'}] if app == 'radarr' else []

        m.stalled_downloads_once(stall_hours=72, now=now, fetch_torrents=lambda: [t], fetch_queue=queue,
                                 remove_queue=lambda a, i: removed.append((a, i)), log=False)
        t2 = {**t, 'completed': 500_001}
        later = now + 10 * 3600
        res = m.stalled_downloads_once(stall_hours=72, now=later, fetch_torrents=lambda: [t2], fetch_queue=queue,
                                       remove_queue=lambda a, i: removed.append((a, i)), log=False)
        self.assertEqual(removed, [])
        self.assertEqual(res['removed'], [])
        saved = json.loads((self.root / 'state/stalled-downloads.json').read_text())
        self.assertEqual(saved['bbb222']['last_progress_at'], later)
        self.assertEqual(saved['bbb222']['completed'], 500_001)

    def test_cold_start_handles_ancient_and_fresh_downloads_and_prunes_gone_hashes(self):
        now = 1_800_000_000.0
        state_path = self.root / 'state/stalled-downloads.json'
        m.save_json(state_path, {'gone999': {'completed': 10, 'last_progress_at': now - 999, 'first_seen_at': now - 999}}, private=True)
        torrents = [
            {
                'hash': 'ancient1',
                'name': 'Ancient Stall',
                'state': 'stalledDL',
                'dlspeed': 0,
                'progress': 0.25,
                'completed': 1000,
                'added_on': now - 200 * 3600,
                'last_activity': now - 100 * 3600,
            },
            {
                'hash': 'fresh2',
                'name': 'Fresh Meta',
                'state': 'metaDL',
                'dlspeed': 0,
                'progress': 0.0,
                'completed': 0,
                'added_on': now - 300,
                'last_activity': -1,
            },
            {
                'hash': 'future3',
                'name': 'Clock Skew',
                'state': 'stalledDL',
                'dlspeed': 0,
                'progress': 0.1,
                'completed': 100,
                'added_on': now + 600,
                'last_activity': now + 600,
            },
        ]
        removed = []
        queue = lambda app: [
            {'id': 1, 'downloadId': 'ANCIENT1', 'title': 'Ancient Stall'},
            {'id': 2, 'downloadId': 'FRESH2', 'title': 'Fresh Meta'},
            {'id': 3, 'downloadId': 'FUTURE3', 'title': 'Clock Skew'},
        ] if app == 'radarr' else []

        res = m.stalled_downloads_once(stall_hours=72, now=now, fetch_torrents=lambda: torrents,
                                       fetch_queue=queue, remove_queue=lambda a, i: removed.append((a, i)), log=False)
        self.assertEqual(removed, [('radarr', [1])])
        saved = json.loads(state_path.read_text())
        self.assertNotIn('gone999', saved)
        self.assertNotIn('ancient1', saved)
        self.assertEqual(saved['fresh2']['last_progress_at'], now - 300)
        self.assertEqual(saved['future3']['last_progress_at'], now)
        self.assertEqual(len(res['removed']), 1)

    def test_excludes_paused_uploading_downloading_and_untracked_torrents(self):
        now = 1_800_000_000.0
        old = now - 200 * 3600
        torrents = [
            {'hash': 'paused1', 'name': 'Paused', 'state': 'stoppedDL', 'dlspeed': 0, 'progress': 0.2, 'completed': 10, 'added_on': old, 'last_activity': old},
            {'hash': 'paused2', 'name': 'PausedLegacy', 'state': 'pausedDL', 'dlspeed': 0, 'progress': 0.2, 'completed': 10, 'added_on': old, 'last_activity': old},
            {'hash': 'seeding1', 'name': 'Completed', 'state': 'stalledUP', 'dlspeed': 0, 'progress': 1.0, 'completed': 100, 'added_on': old, 'last_activity': old},
            {'hash': 'active1', 'name': 'Downloading', 'state': 'downloading', 'dlspeed': 1024, 'progress': 0.5, 'completed': 50, 'added_on': old, 'last_activity': old},
            {'hash': 'stalledspeed', 'name': 'NonzeroSpeed', 'state': 'stalledDL', 'dlspeed': 10, 'progress': 0.5, 'completed': 50, 'added_on': old, 'last_activity': old},
            {'hash': 'manual1', 'name': 'ManualStall', 'state': 'stalledDL', 'dlspeed': 0, 'progress': 0.3, 'completed': 30, 'added_on': old, 'last_activity': old},
        ]
        removed = []
        queue = lambda app: [
            {'id': 10, 'downloadId': 'PAUSED1', 'title': 'Paused'},
            {'id': 11, 'downloadId': 'PAUSED2', 'title': 'PausedLegacy'},
            {'id': 12, 'downloadId': 'SEEDING1', 'title': 'Completed'},
            {'id': 13, 'downloadId': 'ACTIVE1', 'title': 'Downloading'},
            {'id': 14, 'downloadId': 'STALLEDSPEED', 'title': 'NonzeroSpeed'},
        ] if app == 'radarr' else []

        res = m.stalled_downloads_once(stall_hours=72, now=now, fetch_torrents=lambda: torrents,
                                       fetch_queue=queue, remove_queue=lambda a, i: removed.append((a, i)), log=False)
        self.assertEqual(removed, [])
        self.assertEqual(res['removed'], [])
        self.assertEqual(res['tracked_stalled'], [])

    def test_sonarr_season_pack_uses_bulk_delete_and_radarr_single_uses_single_delete(self):
        now = 1_800_000_000.0
        old = now - 120 * 3600
        torrents = [
            {'hash': 'pack111', 'name': 'Show S01', 'state': 'stalledDL', 'dlspeed': 0, 'progress': 0.26, 'completed': 1000, 'added_on': old, 'last_activity': old},
            {'hash': 'movie222', 'name': 'Movie 2023', 'state': 'stalledDL', 'dlspeed': 0, 'progress': 0.61, 'completed': 2000, 'added_on': old, 'last_activity': old},
        ]
        requests_made = []

        def fake_urlopen(req, timeout=None):
            requests_made.append((req.get_method(), req.full_url, req.data, req.headers.get('X-api-key')))
            return io.BytesIO(b'')

        def fake_queue(app):
            if app == 'sonarr':
                return [
                    {'id': 301, 'downloadId': 'PACK111', 'title': 'Show.S01.1080p'},
                    {'id': 302, 'downloadId': 'PACK111', 'title': 'Show.S01.1080p'},
                    {'id': 303, 'downloadId': 'PACK111', 'title': 'Show.S01.1080p'},
                ]
            return [{'id': 401, 'downloadId': 'MOVIE222', 'title': 'Movie (2023)'}]

        with patch.object(m, '_arr_api_key', side_effect=lambda app: app + '-key'), \
                patch('urllib.request.urlopen', side_effect=fake_urlopen):
            res = m.stalled_downloads_once(stall_hours=72, now=now, fetch_torrents=lambda: torrents,
                                           fetch_queue=fake_queue, log=False)

        self.assertEqual(len(res['removed']), 2)
        self.assertEqual(len(requests_made), 2)
        radarr_call, sonarr_call = requests_made
        self.assertEqual(radarr_call[0], 'DELETE')
        self.assertEqual(
            radarr_call[1],
            'http://127.0.0.1:7878/api/v3/queue/401?removeFromClient=true&blocklist=true&skipRedownload=false',
        )
        self.assertIsNone(radarr_call[2])
        self.assertEqual(sonarr_call[0], 'DELETE')
        self.assertEqual(
            sonarr_call[1],
            'http://127.0.0.1:8989/api/v3/queue/bulk?removeFromClient=true&blocklist=true&skipRedownload=false',
        )
        self.assertEqual(json.loads(sonarr_call[2].decode()), {'ids': [301, 302, 303]})

    def test_dry_run_does_not_delete_or_write_state(self):
        now = 1_800_000_000.0
        old = now - 100 * 3600
        torrents = [
            {'hash': 'dry111', 'name': 'Dry Movie', 'state': 'stalledDL', 'dlspeed': 0, 'progress': 0.4, 'completed': 100, 'added_on': old, 'last_activity': old},
        ]
        removed = []
        res = m.stalled_downloads_once(
            stall_hours=72,
            dry_run=True,
            now=now,
            fetch_torrents=lambda: torrents,
            fetch_queue=lambda app: [{'id': 99, 'downloadId': 'DRY111', 'title': 'Dry Movie'}] if app == 'radarr' else [],
            remove_queue=lambda a, i: removed.append((a, i)),
            log=False,
        )
        self.assertEqual(removed, [])
        self.assertTrue(res['dry_run'])
        self.assertEqual(len(res['removed']), 1)
        self.assertEqual(res['removed'][0]['action'], 'would_remove')
        self.assertEqual(res['removed'][0]['queue_ids'], [99])
        self.assertFalse((self.root / 'state/stalled-downloads.json').exists())


if __name__ == '__main__':
    unittest.main()
