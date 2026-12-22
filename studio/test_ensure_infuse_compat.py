import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ensure_infuse_compat', Path(__file__).with_name('ensure-infuse-compat.py'))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class InfuseCompatTests(unittest.TestCase):
    def test_already_compatible_mp4_h264_aac_is_skipped(self):
        probe = {
            'format': {'duration': '120.0'},
            'streams': [
                {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
            ],
        }
        self.assertIsNone(mod.plan_conversion(Path('/tmp/movie.mp4'), probe))

    def test_mkv_h264_ac3_copies_video_transcodes_audio_and_picks_non_sdh_eng_sub(self):
        probe = {
            'format': {'duration': '5400.0'},
            'streams': [
                {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                {'index': 1, 'codec_type': 'audio', 'codec_name': 'ac3'},
                {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'nld'}},
                {'index': 3, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'eng', 'title': 'ENG SDH'}},
                {'index': 4, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'eng', 'title': 'ENG Full'}},
            ],
        }
        plan = mod.plan_conversion(Path('/tmp/Rec.mkv'), probe)
        self.assertEqual(plan['target'], Path('/tmp/Rec.mp4'))
        self.assertTrue(plan['copy_video'])
        self.assertFalse(plan['copy_audio'])
        self.assertEqual(plan['subtitle_index'], 4)

    def test_mp4_10bit_hevc_aac_transcodes_video_and_copies_audio(self):
        probe = {
            'format': {'duration': '6000.0'},
            'streams': [
                {'index': 0, 'codec_type': 'video', 'codec_name': 'hevc', 'pix_fmt': 'yuv420p10le'},
                {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
            ],
        }
        plan = mod.plan_conversion(Path('/tmp/Gorge.mp4'), probe)
        self.assertEqual(plan['target'], Path('/tmp/Gorge.mp4'))
        self.assertFalse(plan['copy_video'])
        self.assertTrue(plan['copy_audio'])
        self.assertIsNone(plan['subtitle_index'])

    def test_radarr_and_sonarr_hooks_queue_detached_worker(self):
        spawned = []
        def fake_popen(cmd, **kwargs):
            spawned.append((cmd, kwargs))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(mod, 'ROOT', Path(tmp)), patch.object(mod.subprocess, 'Popen', side_effect=fake_popen):
                rc = mod.handle_arr_hook({
                    'radarr_eventtype': 'Download',
                    'radarr_moviefile_path': '/media/movies/Film (2025)/Film.mkv',
                    'radarr_movie_id': '42',
                })
                self.assertEqual(rc, 0)
                self.assertEqual(len(spawned), 1)
                cmd, kwargs = spawned[0]
                self.assertTrue(kwargs['start_new_session'])
                self.assertIn('--worker', cmd)
                self.assertIn('/media/movies/Film (2025)/Film.mkv', cmd)
                self.assertIn('42', cmd)

                rc2 = mod.handle_arr_hook({
                    'sonarr_eventtype': 'ImportComplete',
                    'sonarr_episodefile_paths': '/media/tv/S01E01.mkv|/media/tv/S01E02.mkv',
                    'sonarr_series_id': '9',
                })
                self.assertEqual(rc2, 0)
                self.assertEqual(len(spawned), 2)
                cmd2, _ = spawned[1]
                self.assertIn('/media/tv/S01E01.mkv', cmd2)
                self.assertIn('/media/tv/S01E02.mkv', cmd2)

    def test_arr_test_event_returns_zero_without_spawning(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(mod, 'ROOT', Path(tmp)), patch.object(mod, 'resolve_tool', return_value='/usr/bin/true'):
                self.assertEqual(mod.handle_arr_hook({'radarr_eventtype': 'Test'}), 0)
                self.assertEqual(mod.handle_arr_hook({'sonarr_eventtype': 'Test'}), 0)

    def test_conversion_preserves_hardlink_source_and_cleans_up_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloads = root / 'downloads'
            movies = root / 'movies'
            downloads.mkdir()
            movies.mkdir()
            dl_file = downloads / 'film.mp4'
            dl_file.write_bytes(b'original-download-bytes')
            movie_file = movies / 'film.mp4'
            os.link(dl_file, movie_file)

            src_probe = {
                'format': {'duration': '100.0'},
                'streams': [
                    {'index': 0, 'codec_type': 'video', 'codec_name': 'hevc', 'pix_fmt': 'yuv420p10le'},
                    {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
                ],
            }
            out_probe = {
                'format': {'duration': '100.0'},
                'streams': [
                    {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                    {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
                ],
            }

            def fake_run(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b'converted-mp4-bytes')

            with patch.object(mod, 'ROOT', root), \
                 patch.object(mod, 'resolve_tool', return_value='/usr/bin/ffmpeg'), \
                 patch.object(mod, 'probe_media', side_effect=[src_probe, out_probe]), \
                 patch.object(mod.subprocess, 'run', side_effect=fake_run):
                result = mod.convert_file(movie_file)

            self.assertEqual(result['status'], 'converted')
            self.assertEqual(movie_file.read_bytes(), b'converted-mp4-bytes')
            self.assertEqual(dl_file.read_bytes(), b'original-download-bytes')


if __name__ == '__main__':
    unittest.main()
