#!/usr/bin/env python3
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse
import urllib.request

ROOT = Path.home() / '.local/share/media-server'
BAZARR_URL = 'http://127.0.0.1:6767'
DEFAULT_SUBF2M_USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

CANONICAL_SCALAR_SETTINGS = {
    ('general', 'minimum_score_movie'): 70,
    ('general', 'minimum_score'): 85,
    ('general', 'ignore_pgs_subs'): True,
    ('general', 'ignore_vobsub_subs'): True,
    ('subsync', 'use_subsync'): True,
    ('subsync', 'gss'): False,
    ('subsync', 'no_fix_framerate'): False,
    ('subsync', 'max_offset_seconds'): 120,
    ('subsync', 'quality_max_offset_seconds'): 60,
    ('subsync', 'use_subsync_threshold'): False,
    ('subsync', 'use_subsync_movie_threshold'): False,
    ('subf2m', 'verify_ssl'): True,
}
CANONICAL_SUBZERO_MODS = ['common', 'OCR_fixes']
REQUIRED_PROVIDERS = ('subf2m',)
FORBIDDEN_PROVIDERS = ('subtitlecat',)


def load_compat_module():
    path = Path(__file__).with_name('ensure-infuse-compat.py')
    spec = importlib.util.spec_from_file_location('ensure_infuse_compat', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read_bazarr_api_key(root=None):
    cfg = (root or ROOT) / 'state/bazarr/config/config.yaml'
    match = re.search(
        r'^auth:\s*\n(?:[ \t]+.*\n)*?[ \t]+apikey:\s*(\S+)',
        cfg.read_text(encoding='utf-8'),
        re.M,
    )
    if not match:
        raise RuntimeError(f'Bazarr API key not found in {cfg}')
    return match.group(1).strip("'\"")


def bazarr_get_settings(api_key, base_url=BAZARR_URL):
    req = urllib.request.Request(f'{base_url}/api/system/settings', headers={'X-API-KEY': api_key})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode('utf-8'))


def bazarr_post_settings(api_key, form_pairs, base_url=BAZARR_URL):
    encoded = urllib.parse.urlencode(form_pairs).encode('utf-8')
    req = urllib.request.Request(
        f'{base_url}/api/system/settings',
        data=encoded,
        headers={'X-API-KEY': api_key, 'Content-Type': 'application/x-www-form-urlencoded'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=30):
        pass


def check_bazarr_settings(settings):
    mismatches = []
    for (section, key), expected in CANONICAL_SCALAR_SETTINGS.items():
        actual = (settings.get(section) or {}).get(key)
        if actual != expected:
            mismatches.append({
                'setting': f'{section}.{key}',
                'expected': expected,
                'actual': actual,
            })

    actual_mods = [m for m in ((settings.get('general') or {}).get('subzero_mods') or []) if m]
    if set(actual_mods) != set(CANONICAL_SUBZERO_MODS):
        mismatches.append({
            'setting': 'general.subzero_mods',
            'expected': CANONICAL_SUBZERO_MODS,
            'actual': actual_mods,
        })

    providers = list((settings.get('general') or {}).get('enabled_providers') or [])
    for provider in REQUIRED_PROVIDERS:
        if provider not in providers:
            mismatches.append({
                'setting': 'general.enabled_providers',
                'expected': f'includes {provider}',
                'actual': providers,
            })
    for provider in FORBIDDEN_PROVIDERS:
        if provider in providers:
            mismatches.append({
                'setting': 'general.enabled_providers',
                'expected': f'excludes {provider}',
                'actual': providers,
            })

    ua = ((settings.get('subf2m') or {}).get('user_agent') or '').strip()
    if not ua:
        mismatches.append({
            'setting': 'subf2m.user_agent',
            'expected': 'non-empty browser user-agent',
            'actual': ua,
        })

    return {'ok': not mismatches, 'mismatches': mismatches}


def build_settings_form(current_settings):
    pairs = []
    for (section, key), value in CANONICAL_SCALAR_SETTINGS.items():
        if isinstance(value, bool):
            encoded_val = 'true' if value else 'false'
        else:
            encoded_val = str(value)
        pairs.append((f'settings-{section}-{key}', encoded_val))

    current_mods = [m for m in ((current_settings.get('general') or {}).get('subzero_mods') or []) if m]
    for mod in current_mods:
        if mod not in CANONICAL_SUBZERO_MODS:
            pairs.append((f'subzero-{mod}', 'false'))
    for mod in CANONICAL_SUBZERO_MODS:
        if mod not in current_mods:
            pairs.append((f'subzero-{mod}', 'true'))

    providers = [
        p for p in ((current_settings.get('general') or {}).get('enabled_providers') or [])
        if p not in FORBIDDEN_PROVIDERS
    ]
    for provider in REQUIRED_PROVIDERS:
        if provider not in providers:
            providers.append(provider)
    for provider in providers:
        pairs.append(('settings-general-enabled_providers', provider))

    current_ua = ((current_settings.get('subf2m') or {}).get('user_agent') or '').strip()
    pairs.append(('settings-subf2m-user_agent', current_ua or DEFAULT_SUBF2M_USER_AGENT))
    return pairs


def apply_bazarr_settings(root=None, base_url=BAZARR_URL):
    root = root or ROOT
    api_key = read_bazarr_api_key(root)
    before = bazarr_get_settings(api_key, base_url=base_url)
    initial = check_bazarr_settings(before)
    if initial['ok']:
        return {'applied': False, 'verified': True, 'mismatches': []}

    receipt = root / 'checks/reconcile-subtitles' / datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    receipt.mkdir(parents=True, mode=0o700, exist_ok=True)
    before_path = receipt / 'before.json'
    before_path.touch(mode=0o600)
    before_path.write_text(json.dumps(before, indent=2), encoding='utf-8')

    form_pairs = build_settings_form(before)
    bazarr_post_settings(api_key, form_pairs, base_url=base_url)

    after = bazarr_get_settings(api_key, base_url=base_url)
    after_path = receipt / 'after.json'
    after_path.touch(mode=0o600)
    after_path.write_text(json.dumps(after, indent=2), encoding='utf-8')

    verified = check_bazarr_settings(after)
    return {
        'applied': True,
        'verified': verified['ok'],
        'receipt': str(receipt),
        'mismatches': verified['mismatches'],
    }


def probe_duration(ffprobe, video_path):
    proc = subprocess.run(
        [ffprobe, '-v', 'error', '-show_entries', 'format=duration',
         '-of', 'default=noprint_wrappers=1:nokey=1', str(video_path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def audit_video(compat, ffprobe, video_path):
    findings = []
    sidecars = compat.get_english_sidecars(video_path)
    if not sidecars:
        findings.append({'video': str(video_path), 'issue': 'missing_english_srt'})
        return findings

    unlabeled = video_path.with_suffix('.srt')
    if unlabeled.is_file():
        findings.append({
            'video': str(video_path),
            'subtitle': str(unlabeled),
            'issue': 'duplicate_unlabeled_srt',
        })

    duration = probe_duration(ffprobe, video_path)
    tv = compat.is_tv_path(video_path)
    for srt in sidecars:
        check = compat.validate_srt_file(srt, video_duration=duration, is_tv=tv)
        if not check['ok']:
            findings.append({
                'video': str(video_path),
                'subtitle': str(srt),
                'issues': check['issues'],
                'cue_count': check['cue_count'],
                'last_cue_s': check['last_cue_s'],
                'video_duration_s': round(duration, 2) if duration is not None else None,
                'ratio': check['ratio'],
                'latin_ratio': check['latin_ratio'],
                'english_ratio': check['english_ratio'],
            })
    return findings


def audit_library(directories, max_workers=8):
    compat = load_compat_module()
    ffprobe = compat.resolve_tool('ffprobe')
    videos = []
    for directory in directories:
        d = Path(directory)
        if d.is_dir():
            videos.extend(compat.collect_media_files(d))
    videos.sort()

    findings = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for video_findings in pool.map(lambda v: audit_video(compat, ffprobe, v), videos):
            findings.extend(video_findings)

    by_issue = {}
    for item in findings:
        for name in item.get('issues') or [item['issue']]:
            by_issue[name] = by_issue.get(name, 0) + 1

    return {
        'ok': not findings,
        'total_videos': len(videos),
        'issues_count': len(findings),
        'by_issue': by_issue,
        'issues': findings,
    }


def main():
    parser = argparse.ArgumentParser(description='Check/apply canonical Bazarr subtitle settings and audit library SRTs.')
    parser.add_argument('--check', action='store_true', help='Verify live Bazarr settings against canonical policy (read-only)')
    parser.add_argument('--apply', action='store_true', help='Apply canonical Bazarr settings with private before/after snapshots')
    parser.add_argument('--audit', action='store_true', help='Audit movie/TV library subtitles (read-only)')
    parser.add_argument('--dir', action='append', dest='dirs', help='Directory to audit (repeatable; defaults to media/movies and media/tv)')
    args = parser.parse_args()

    if args.apply and args.check:
        parser.error('Use either --check or --apply, not both')
    if not (args.check or args.apply or args.audit):
        args.check = True

    output = {}
    ok = True
    if args.check:
        api_key = read_bazarr_api_key()
        res = check_bazarr_settings(bazarr_get_settings(api_key))
        output['bazarr'] = res
        ok = ok and res['ok']
    elif args.apply:
        res = apply_bazarr_settings()
        output['bazarr'] = res
        ok = ok and res['verified']

    if args.audit:
        dirs = [Path(d) for d in args.dirs] if args.dirs else [ROOT / 'media/movies', ROOT / 'media/tv']
        res = audit_library(dirs)
        output['audit'] = res
        ok = ok and res['ok']

    print(json.dumps(output, indent=2))
    if not ok:
        sys.exit(1)


if __name__ == '__main__':
    main()
