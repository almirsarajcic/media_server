"""External Jackett updater must verify version, swap atomically, and roll back on failed health."""
import importlib.util
import io
import json
import pathlib
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('update_jackett', pathlib.Path(__file__).with_name('update-jackett.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def make_jackett_tar(path, marker='new-binary'):
    with tarfile.open(path, 'w:gz') as tf:
        data = marker.encode()
        info = tarfile.TarInfo('Jackett/jackett')
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))


class UpdateJackettTests(unittest.TestCase):
    def _setup_root(self, temp):
        root = pathlib.Path(temp)
        (root / 'apps/Jackett').mkdir(parents=True)
        (root / 'apps/Jackett/jackett').write_text('old-binary')
        (root / 'state/jackett/Jackett').mkdir(parents=True)
        (root / 'state/jackett/Jackett/log.txt').write_text('2026-12-19 Info Starting Jackett v0.24.2850\n')
        return root

    def test_noop_when_already_up_to_date(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self._setup_root(temp)
            with patch.object(m, 'fetch_latest_release', return_value={'version': 'v0.24.2850', 'url': 'https://github.com/Jackett/Jackett/releases/download/v0.24.2850/Jackett.Binaries.macOSARM64.tar.gz'}), \
                 patch.object(m, 'media_control') as ctrl:
                res = m.run_update(root=root)
            self.assertEqual(res['status'], 'up_to_date')
            ctrl.assert_not_called()

    def test_skips_when_intentionally_stopped(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self._setup_root(temp)
            (root / 'state/status.json').write_text(json.dumps({'services': {'jackett': {'intentional_stop': True}}}))
            with patch.object(m, 'fetch_latest_release') as fetch:
                res = m.run_update(root=root)
            self.assertEqual(res['status'], 'skipped')
            fetch.assert_not_called()

    def test_updates_and_records_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self._setup_root(temp)
            calls = []
            with patch.object(m, 'fetch_latest_release', return_value={'version': 'v0.25.225', 'url': 'https://github.com/Jackett/Jackett/releases/download/v0.25.225/Jackett.Binaries.macOSARM64.tar.gz'}), \
                 patch.object(m, 'download_archive', side_effect=lambda u, p: make_jackett_tar(p, 'v0.25.225-bin')), \
                 patch.object(m, 'media_control', side_effect=lambda action, root=None: calls.append(action)), \
                 patch.object(m, 'wait_jackett_healthy', return_value=True):
                res = m.run_update(root=root)
            self.assertEqual(res['status'], 'updated')
            self.assertEqual(calls, ['stop', 'start'])
            self.assertEqual((root / 'apps/Jackett/jackett').read_text(), 'v0.25.225-bin')
            self.assertEqual((root / 'apps/Jackett.previous/jackett').read_text(), 'old-binary')
            self.assertEqual(m.current_version(root), 'v0.25.225')

    def test_rolls_back_when_health_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self._setup_root(temp)
            health = iter([False, True])
            with patch.object(m, 'fetch_latest_release', return_value={'version': 'v0.25.225', 'url': 'https://github.com/Jackett/Jackett/releases/download/v0.25.225/Jackett.Binaries.macOSARM64.tar.gz'}), \
                 patch.object(m, 'download_archive', side_effect=lambda u, p: make_jackett_tar(p, 'broken-bin')), \
                 patch.object(m, 'media_control'), \
                 patch.object(m, 'wait_jackett_healthy', side_effect=lambda timeout=35: next(health)):
                with self.assertRaises(RuntimeError):
                    m.run_update(root=root)
            self.assertEqual((root / 'apps/Jackett/jackett').read_text(), 'old-binary')
            receipt = json.loads((root / 'checks/jackett-update/last.json').read_text())
            self.assertTrue(receipt['rolled_back'])


if __name__ == '__main__':
    unittest.main()
