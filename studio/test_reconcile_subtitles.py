import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('reconcile_subtitles', Path(__file__).with_name('reconcile-subtitles.py'))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def canonical_settings():
    return {
        'general': {
            'minimum_score_movie': 70,
            'minimum_score': 85,
            'ignore_pgs_subs': True,
            'ignore_vobsub_subs': True,
            'subzero_mods': ['common', 'OCR_fixes'],
            'enabled_providers': ['yifysubtitles', 'gestdown', 'titlovi', 'subf2m'],
        },
        'subsync': {
            'use_subsync': True,
            'gss': False,
            'no_fix_framerate': False,
            'max_offset_seconds': 120,
            'quality_max_offset_seconds': 60,
            'use_subsync_threshold': False,
            'use_subsync_movie_threshold': False,
        },
        'subf2m': {
            'user_agent': 'Mozilla/5.0 Test',
            'verify_ssl': True,
        },
    }


def make_srt(n_cues, start_s=10, step_s=2, line='The man and you have what this is for.'):
    blocks = []
    for i in range(n_cues):
        sec = start_s + i * step_s
        h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
        blocks.append(f'{i + 1}\n{h:02d}:{m:02d}:{s:02d},000 --> {h:02d}:{m:02d}:{s:02d},900\n{line}')
    return '\n\n'.join(blocks) + '\n'


class ReconcileSubtitlesTests(unittest.TestCase):
    def test_check_bazarr_settings_passes_canonical_and_detects_drift(self):
        good = canonical_settings()
        self.assertTrue(mod.check_bazarr_settings(good)['ok'])

        drifted = copy.deepcopy(good)
        drifted['general']['minimum_score_movie'] = 85
        drifted['general']['minimum_score'] = 90
        drifted['general']['ignore_pgs_subs'] = False
        drifted['general']['enabled_providers'] = ['yifysubtitles', 'subtitlecat']
        drifted['subsync']['gss'] = True
        drifted['subf2m']['user_agent'] = ''
        res = mod.check_bazarr_settings(drifted)
        self.assertFalse(res['ok'])
        keys = {m['setting'] for m in res['mismatches']}
        self.assertIn('general.minimum_score_movie', keys)
        self.assertIn('general.minimum_score', keys)
        self.assertIn('general.ignore_pgs_subs', keys)
        self.assertIn('general.enabled_providers', keys)
        self.assertIn('subsync.gss', keys)
        self.assertIn('subf2m.user_agent', keys)

    def test_build_settings_form_preserves_other_providers_and_toggles_subzero_mods(self):
        drifted = canonical_settings()
        drifted['general']['enabled_providers'] = ['yifysubtitles', 'opensubtitlescom', 'subtitlecat']
        drifted['general']['subzero_mods'] = ['common', 'remove_HI']
        drifted['subf2m']['user_agent'] = ''

        pairs = mod.build_settings_form(drifted)
        providers = [v for k, v in pairs if k == 'settings-general-enabled_providers']
        self.assertEqual(providers, ['yifysubtitles', 'opensubtitlescom', 'subf2m'])
        self.assertIn(('subzero-remove_HI', 'false'), pairs)
        self.assertIn(('subzero-OCR_fixes', 'true'), pairs)
        self.assertNotIn(('subzero-common', 'true'), pairs)
        self.assertIn(('settings-subf2m-user_agent', mod.DEFAULT_SUBF2M_USER_AGENT), pairs)

    def test_apply_bazarr_settings_writes_private_snapshots_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state/bazarr/config').mkdir(parents=True)
            (root / 'state/bazarr/config/config.yaml').write_text('auth:\n  apikey: secret\n', encoding='utf-8')
            before = canonical_settings()
            before['general']['minimum_score_movie'] = 85
            after = canonical_settings()
            posted = []

            with patch.object(mod, 'bazarr_get_settings', side_effect=[before, after]), \
                 patch.object(mod, 'bazarr_post_settings', side_effect=lambda k, p, base_url=None: posted.append(p)):
                res = mod.apply_bazarr_settings(root=root)

            self.assertTrue(res['applied'])
            self.assertTrue(res['verified'])
            self.assertEqual(len(posted), 1)
            receipt = Path(res['receipt'])
            self.assertTrue((receipt / 'before.json').is_file())
            self.assertTrue((receipt / 'after.json').is_file())
            self.assertEqual((receipt / 'before.json').stat().st_mode & 0o777, 0o600)

    def test_audit_library_detects_missing_duplicate_non_english_and_ratio_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            movies = root / 'movies'
            tv = root / 'tv'
            (movies / 'Good (2025)').mkdir(parents=True)
            (movies / 'Missing (2025)').mkdir(parents=True)
            (movies / 'Dup (2025)').mkdir(parents=True)
            (movies / 'BadLang (2025)').mkdir(parents=True)
            (movies / 'Truncated (2025)').mkdir(parents=True)
            (tv / 'Show' / 'Season 1').mkdir(parents=True)

            good_vid = movies / 'Good (2025)/Good (2025).mp4'
            good_vid.write_bytes(b'v')
            (movies / 'Good (2025)/Good (2025).en.srt').write_text(make_srt(60), encoding='utf-8')

            miss_vid = movies / 'Missing (2025)/Missing (2025).mp4'
            miss_vid.write_bytes(b'v')

            dup_vid = movies / 'Dup (2025)/Dup (2025).mp4'
            dup_vid.write_bytes(b'v')
            (movies / 'Dup (2025)/Dup (2025).en.srt').write_text(make_srt(60), encoding='utf-8')
            (movies / 'Dup (2025)/Dup (2025).srt').write_text(make_srt(60), encoding='utf-8')

            bad_vid = movies / 'BadLang (2025)/BadLang (2025).mp4'
            bad_vid.write_bytes(b'v')
            (movies / 'BadLang (2025)/BadLang (2025).en.srt').write_text(
                make_srt(60, line='مرحبا بكم في هذا الفيلم الرائع'), encoding='utf-8'
            )

            trunc_vid = movies / 'Truncated (2025)/Truncated (2025).mp4'
            trunc_vid.write_bytes(b'v')
            (movies / 'Truncated (2025)/Truncated (2025).en.srt').write_text(make_srt(60), encoding='utf-8')

            ep_vid = tv / 'Show/Season 1/Show - S01E01.mp4'
            ep_vid.write_bytes(b'v')
            (tv / 'Show/Season 1/Show - S01E01.en.srt').write_text(make_srt(30, start_s=5, step_s=3), encoding='utf-8')

            durations = {
                good_vid: 130.0,
                miss_vid: 130.0,
                dup_vid: 130.0,
                bad_vid: 130.0,
                trunc_vid: 300.0,
                ep_vid: 100.0,
            }

            with patch.object(mod, 'probe_duration', side_effect=lambda ffprobe, v: durations[v]):
                report = mod.audit_library([movies, tv], max_workers=1)

            self.assertFalse(report['ok'])
            self.assertEqual(report['total_videos'], 6)
            self.assertEqual(report['by_issue'].get('missing_english_srt'), 1)
            self.assertEqual(report['by_issue'].get('duplicate_unlabeled_srt'), 1)
            self.assertEqual(report['by_issue'].get('non_english'), 1)
            self.assertEqual(report['by_issue'].get('duration_ratio_mismatch'), 1)


if __name__ == '__main__':
    unittest.main()
