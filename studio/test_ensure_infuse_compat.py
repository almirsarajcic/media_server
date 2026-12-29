import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ensure_infuse_compat', Path(__file__).with_name('ensure-infuse-compat.py'))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def make_srt(n_cues, prefix_ads=False, start_s=10, step_s=2, line='The man and you have what this is for.'):
    blocks = []
    idx = 1
    if prefix_ads:
        blocks.append(f'{idx}\n00:00:02,000 --> 00:00:06,000\nDownloaded from\nYTS.MX')
        idx += 1
    for i in range(n_cues):
        sec = start_s + i * step_s
        h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
        blocks.append(f'{idx}\n{h:02d}:{m:02d}:{s:02d},000 --> {h:02d}:{m:02d}:{s:02d},900\n{line}')
        idx += 1
    return '\n\n'.join(blocks) + '\n'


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

    def test_conversion_uses_non_video_temp_extension_and_preserves_hardlink(self):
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

            captured_cmds = []
            def fake_run(cmd, **kwargs):
                captured_cmds.append(cmd)
                Path(cmd[-1]).write_bytes(b'converted-mp4-bytes')

            with patch.object(mod, 'ROOT', root), \
                 patch.object(mod, 'resolve_tool', return_value='/usr/bin/ffmpeg'), \
                 patch.object(mod, 'probe_media', side_effect=[src_probe, out_probe]), \
                 patch.object(mod.subprocess, 'run', side_effect=fake_run):
                result = mod.convert_file(movie_file)

            self.assertEqual(result['status'], 'converted')
            self.assertEqual(movie_file.read_bytes(), b'converted-mp4-bytes')
            self.assertEqual(dl_file.read_bytes(), b'original-download-bytes')
            self.assertEqual(len(captured_cmds), 1)
            tmp_out = Path(captured_cmds[0][-1])
            self.assertEqual(tmp_out.suffix, '.tmp')
            self.assertNotIn(tmp_out.suffix, mod.VIDEO_EXTS)
            self.assertEqual(captured_cmds[0][-3:-1], ['-f', 'mp4'])

    def test_bundled_english_srt_imported_ad_stripped_and_forced_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_dir = root / 'downloads' / 'Film.2025'
            subs_dir = dl_dir / 'Subs'
            mov_dir = root / 'movies' / 'Film (2025)'
            subs_dir.mkdir(parents=True)
            mov_dir.mkdir(parents=True)

            dl_vid = dl_dir / 'Film.2025.mp4'
            dl_vid.write_bytes(b'video')
            (dl_dir / 'Film.2025.srt').write_text(make_srt(3, prefix_ads=False), encoding='utf-8')
            (subs_dir / 'Forced.eng.srt').write_text(make_srt(60, prefix_ads=False), encoding='utf-8')
            (subs_dir / 'English.srt').write_text(make_srt(60, prefix_ads=True), encoding='utf-8')
            mov_vid = mov_dir / 'Film (2025).mp4'
            mov_vid.write_bytes(b'video')

            compat_probe = {
                'format': {'duration': '120.0'},
                'streams': [
                    {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                    {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
                ],
            }
            with patch.object(mod, 'ROOT', root), patch.object(mod, 'probe_media', return_value=compat_probe):
                res = mod.convert_file(mov_vid, source_path=dl_vid)

            self.assertEqual(res['status'], 'subtitle_imported')
            out_srt = mov_dir / 'Film (2025).en.srt'
            self.assertTrue(out_srt.is_file())
            content = out_srt.read_text(encoding='utf-8')
            self.assertNotIn('YTS.MX', content)
            self.assertTrue(content.startswith('1\n00:00:10,000'))

    def test_untagged_english_subtitle_fallback_skips_non_english_and_keeps_valid_english(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tv_dir = root / 'tv' / 'Show' / 'Season 1'
            tv_dir.mkdir(parents=True)
            ep_file = tv_dir / 'Show - S01E01.mkv'
            ep_file.write_bytes(b'mkv-bytes')

            src_probe = {
                'format': {'duration': '100.0'},
                'streams': [
                    {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                    {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
                    {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'und', 'title': 'Spanish'}},
                    {'index': 3, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'und'}},
                    {'index': 4, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': ''}},
                ],
            }
            out_probe = {
                'format': {'duration': '100.0'},
                'streams': [
                    {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                    {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
                ],
            }

            non_english_srt = make_srt(35, start_s=5, step_s=2, line='Ovo je hrvatski titl bez engleskih rijeci.')
            english_srt = make_srt(35, start_s=5, step_s=2, line='You know what they have here is right for this.')

            def fake_run(cmd, **kwargs):
                out_path = Path(cmd[-1])
                if '-c:s' in cmd:
                    stream_map = cmd[cmd.index('-map') + 1]
                    if stream_map == '0:3':
                        out_path.write_text(non_english_srt, encoding='utf-8')
                    elif stream_map == '0:4':
                        out_path.write_text(english_srt, encoding='utf-8')
                else:
                    out_path.write_bytes(b'mp4-bytes')

            with patch.object(mod, 'ROOT', root), \
                 patch.object(mod, 'resolve_tool', return_value='/usr/bin/ffmpeg'), \
                 patch.object(mod, 'probe_media', side_effect=[src_probe, out_probe]), \
                 patch.object(mod.subprocess, 'run', side_effect=fake_run):
                res = mod.convert_file(ep_file)

            self.assertEqual(res['status'], 'converted')
            en_srt = tv_dir / 'Show - S01E01.en.srt'
            self.assertTrue(en_srt.is_file())
            self.assertIn('You know what they have', en_srt.read_text(encoding='utf-8'))

    def test_duplicate_unlabeled_srt_removed_only_when_english_sidecar_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mov_dir = root / 'movies' / 'Backrooms (2026)'
            mov_dir.mkdir(parents=True)
            vid = mov_dir / 'Backrooms (2026).mp4'
            vid.write_bytes(b'video')
            unlabeled = mov_dir / 'Backrooms (2026).srt'
            unlabeled.write_text(make_srt(60), encoding='utf-8')

            self.assertIsNone(mod.cleanup_duplicate_unlabeled_srt(vid))
            self.assertTrue(unlabeled.is_file())

            en_srt = mov_dir / 'Backrooms (2026).en.srt'
            en_srt.write_text(make_srt(60), encoding='utf-8')
            removed = mod.cleanup_duplicate_unlabeled_srt(vid)
            self.assertEqual(removed, unlabeled)
            self.assertFalse(unlabeled.is_file())
            self.assertTrue(en_srt.is_file())

    def test_clean_srt_text_strips_promos_zero_duration_email_ass_and_broken_html(self):
        raw = (
            '1\n00:00:00,000 --> 00:00:00,000\ncredits@example.com\n\n'
            '2\n00:00:01,000 --> 00:00:04,000\nVisit osdb.link/abc for more\n\n'
            '3\n00:00:05,000 --> 00:00:08,000\nRipped by: Someone\n\n'
            '4\n00:00:10,000 --> 00:00:14,000\n{\\an8}<font color="#ffff00">Hello <i>world</i></font><br/>x < 5\n\n'
            '5\n00:00:15,000 --> 00:00:18,000\n<i>Unclosed italic<font color="#fff\n'
        )
        cleaned, count = mod.clean_srt_text(raw)
        self.assertEqual(count, 2)
        self.assertNotIn('credits@example.com', cleaned)
        self.assertNotIn('osdb.link', cleaned)
        self.assertNotIn('Ripped by', cleaned)
        self.assertNotIn('\\an8', cleaned)
        self.assertNotIn('<font', cleaned)
        self.assertIn('Hello <i>world</i>\nx < 5', cleaned)
        self.assertIn('2\n00:00:15,000 --> 00:00:18,000\nUnclosed italic\n', cleaned)

    def test_validate_srt_catches_utf8_non_english_cue_count_and_duration_ratio(self):
        bad_utf8 = mod.validate_srt_bytes(b'\xff\xfeinvalid')
        self.assertFalse(bad_utf8['ok'])
        self.assertIn('invalid_utf8', bad_utf8['issues'])

        arabic = make_srt(60, start_s=10, step_s=2, line='مرحبا بكم في هذا الفيلم الرائع جدا اليوم')
        res_arabic = mod.validate_srt_text(arabic, video_duration=130.0)
        self.assertFalse(res_arabic['ok'])
        self.assertIn('non_english', res_arabic['issues'])

        too_short_movie = make_srt(30, start_s=10, step_s=3)
        res_movie = mod.validate_srt_text(too_short_movie, video_duration=100.0, is_tv=False)
        self.assertFalse(res_movie['ok'])
        self.assertIn('too_few_cues', res_movie['issues'])

        res_tv = mod.validate_srt_text(too_short_movie, video_duration=100.0, is_tv=True)
        self.assertTrue(res_tv['ok'])

        valid_movie = make_srt(60, start_s=10, step_s=2)
        res_trunc = mod.validate_srt_text(valid_movie, video_duration=300.0, is_tv=False)
        self.assertFalse(res_trunc['ok'])
        self.assertIn('duration_ratio_mismatch', res_trunc['issues'])

        res_over = mod.validate_srt_text(valid_movie, video_duration=80.0, is_tv=False)
        self.assertFalse(res_over['ok'])
        self.assertIn('duration_ratio_mismatch', res_over['issues'])

        res_ok = mod.validate_srt_text(valid_movie, video_duration=130.0, is_tv=False)
        self.assertTrue(res_ok['ok'])

    def test_process_paths_notifies_bazarr_and_triggers_search_missing_when_no_sub(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state/bazarr/config').mkdir(parents=True)
            (root / 'state/bazarr/config/config.yaml').write_text('auth:\n  apikey: testkey\n', encoding='utf-8')
            ep = root / 'tv/Show/S01E01.mkv'
            ep.parent.mkdir(parents=True)
            ep.write_bytes(b'mkv')
            target = ep.with_suffix('.mp4')

            calls = []
            def fake_send(url, payload, headers, method='POST'):
                calls.append((method, url))

            def fake_convert(path, dry_run=False, source_path=None):
                target.write_bytes(b'mp4')
                return {'status': 'converted', 'source': str(path), 'target': str(target), 'extracted_sub': None}

            with patch.object(mod, 'ROOT', root), \
                 patch.object(mod, 'convert_file', side_effect=fake_convert), \
                 patch.object(mod, 'send_request', side_effect=fake_send):
                mod.process_paths([ep], sonarr_series_id='7')

            bazarr_calls = [u for m, u in calls if m == 'PATCH' and '6767' in u]
            self.assertEqual(len(bazarr_calls), 2)
            self.assertIn('action=scan-disk', bazarr_calls[0])
            self.assertIn('action=search-missing', bazarr_calls[1])

            calls.clear()
            target.with_name(f'{target.stem}.en.srt').write_text(make_srt(30), encoding='utf-8')
            with patch.object(mod, 'ROOT', root), \
                 patch.object(mod, 'convert_file', side_effect=fake_convert), \
                 patch.object(mod, 'send_request', side_effect=fake_send):
                mod.process_paths([ep], sonarr_series_id='7')

            bazarr_calls = [u for m, u in calls if m == 'PATCH' and '6767' in u]
            self.assertEqual(len(bazarr_calls), 1)
            self.assertIn('action=scan-disk', bazarr_calls[0])

    def test_find_sparse_holes_passes_intact_and_catches_sparse_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intact = root / 'intact.mp4'
            intact.write_bytes(b'x' * (256 * 1024))
            holes, hole_bytes = mod.find_sparse_holes(intact)
            self.assertEqual((holes, hole_bytes), (0, 0))

            sparse = root / 'sparse.mkv'
            with open(sparse, 'wb') as fh:
                fh.truncate(16 * 1024 * 1024)
                fh.seek(16 * 1024 * 1024)
                fh.write(b'tail')
            holes, hole_bytes = mod.find_sparse_holes(sparse)
            self.assertGreater(holes, 0)
            self.assertGreater(hole_bytes, 0)

            events = []
            with patch.object(mod, 'log_event', side_effect=events.append), \
                 patch.object(mod, 'probe_media', side_effect=AssertionError('should not probe sparse file')):
                result = mod.convert_file(sparse)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['reason'], 'corrupt_sparse_holes')
            self.assertEqual(result['holes'], holes)
            self.assertEqual(result['hole_bytes'], hole_bytes)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['status'], 'corrupt_sparse_holes')


if __name__ == '__main__':
    unittest.main()
