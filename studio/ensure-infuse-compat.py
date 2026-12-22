#!/usr/bin/env python3
import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = Path.home() / '.local/share/media-server'
VIDEO_EXTS = {'.mp4', '.m4v', '.mov', '.mkv', '.avi', '.webm', '.ts', '.m2ts'}
COMPAT_CONTAINERS = {'.mp4', '.m4v', '.mov'}
COMPAT_PIX_FMTS = {'yuv420p', 'yuvj420p'}
TEXT_SUB_CODECS = {'subrip', 'srt', 'ass', 'ssa', 'webvtt', 'mov_text'}
MIN_FULL_SUB_CUES = 50
SRT_TS_RE = re.compile(r'^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}')
SRT_AD_RE = re.compile(
    r'yts\.mx|yify|downloaded from|official yify|opensubtitles|subtitles by|'
    r'ripped by|synced and corrected by|advertise your product|subscene|addic7ed|podnapisi',
    re.I,
)
ENGLISH_HINT_RE = re.compile(r'\b(the|you|and|that|what|this|have|not|for|are)\b', re.I)
ENG_FILE_RE = re.compile(r'(^|[\W_])(en|eng|english)([\W_]|$)', re.I)
SKIP_SUB_NAME_RE = re.compile(r'(^|[\W_])(forced|commentary)([\W_]|$)', re.I)
HI_SUB_NAME_RE = re.compile(r'(^|[\W_])(sdh|hi|cc)([\W_]|$)', re.I)


def resolve_tool(name):
    bundled = Path.home() / 'Applications/Jellyfin.app/Contents/MacOS' / name
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return str(bundled)
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f'{name} not found')


def log_event(event):
    log_path = ROOT / 'logs/infuse-compat.log'
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {'ts': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
        entry.update(event)
        with log_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(entry) + '\n')
    except OSError:
        pass


def probe_media(path):
    ffprobe = resolve_tool('ffprobe')
    proc = subprocess.run(
        [ffprobe, '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams', str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def pick_english_subtitle(streams):
    candidates = []
    for stream in streams:
        if stream.get('codec_type') != 'subtitle':
            continue
        if (stream.get('codec_name') or '').lower() not in TEXT_SUB_CODECS:
            continue
        tags = {k.lower(): str(v) for k, v in (stream.get('tags') or {}).items()}
        lang = tags.get('language', '').lower()
        title = tags.get('title', '').lower()
        disp = stream.get('disposition') or {}
        if lang not in ('eng', 'en') and 'english' not in title and 'eng' not in title:
            continue
        if disp.get('forced') or 'forced' in title:
            continue
        is_sdh = bool(disp.get('hearing_impaired')) or 'sdh' in title or 'cc' in title
        candidates.append((1 if is_sdh else 0, stream['index']))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


def plan_conversion(path, probe):
    streams = probe.get('streams') or []
    video = next(
        (
            s for s in streams
            if s.get('codec_type') == 'video'
            and not (s.get('disposition') or {}).get('attached_pic')
            and (s.get('codec_name') or '').lower() not in ('mjpeg', 'png')
        ),
        None,
    )
    if video is None:
        raise ValueError(f'No video stream found in {path}')
    audio_streams = [s for s in streams if s.get('codec_type') == 'audio']
    video_codec = (video.get('codec_name') or '').lower()
    pix_fmt = (video.get('pix_fmt') or '').lower()
    video_ok = video_codec == 'h264' and pix_fmt in COMPAT_PIX_FMTS
    audio_ok = all((s.get('codec_name') or '').lower() == 'aac' for s in audio_streams)
    container_ok = path.suffix.lower() in COMPAT_CONTAINERS
    if container_ok and video_ok and audio_ok:
        return None
    target = path.with_suffix('.mp4')
    sub_index = None
    if not container_ok:
        sub_index = pick_english_subtitle(streams)
    duration = float((probe.get('format') or {}).get('duration') or 0.0)
    return {
        'source': path,
        'target': target,
        'video_index': video['index'],
        'audio_indices': [s['index'] for s in audio_streams],
        'copy_video': video_ok,
        'copy_audio': audio_ok,
        'video_codec': video_codec,
        'audio_codecs': [(s.get('codec_name') or '').lower() for s in audio_streams],
        'subtitle_index': sub_index,
        'duration': duration,
    }


def clean_srt_text(raw):
    text = raw.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not text:
        return '', 0
    cleaned = []
    for block in re.split(r'\n\s*\n', text):
        lines = [line.rstrip() for line in block.splitlines()]
        ts_idx = next((i for i, line in enumerate(lines) if SRT_TS_RE.match(line.strip())), None)
        if ts_idx is None or ts_idx + 1 >= len(lines):
            continue
        body = '\n'.join(lines[ts_idx + 1:]).strip()
        if not body or SRT_AD_RE.search(body):
            continue
        cleaned.append((lines[ts_idx].strip(), body))
    out = [f'{idx}\n{ts}\n{body}' for idx, (ts, body) in enumerate(cleaned, 1)]
    return ('\n\n'.join(out) + '\n') if out else '', len(cleaned)


def has_english_sidecar(target):
    stem = target.stem
    return any(
        target.with_name(f'{stem}{suffix}').is_file()
        for suffix in ('.en.srt', '.en.hi.srt', '.en.sdh.srt', '.eng.srt')
    )


def find_bundled_english_srt(source_path):
    if not source_path:
        return None
    src = Path(source_path)
    if not src.parent.is_dir():
        return None
    raw_candidates = []
    exact = src.with_suffix('.srt')
    if exact.is_file():
        raw_candidates.append((0, exact))
    for sub_dir in [src.parent, src.parent / 'Subs', src.parent / 'subs', src.parent / 'Subtitles']:
        if not sub_dir.is_dir():
            continue
        for cand in sorted(sub_dir.glob('*.srt')):
            if cand == exact or not cand.is_file():
                continue
            if SKIP_SUB_NAME_RE.search(cand.stem):
                continue
            if not ENG_FILE_RE.search(cand.stem):
                continue
            priority = 2 if HI_SUB_NAME_RE.search(cand.stem) else 1
            raw_candidates.append((priority, cand))
    raw_candidates.sort(key=lambda item: (item[0], len(item[1].name), str(item[1])))
    for _, cand in raw_candidates:
        try:
            raw = cand.read_text(encoding='utf-8-sig', errors='replace')
        except OSError:
            continue
        cleaned, count = clean_srt_text(raw)
        if count < MIN_FULL_SUB_CUES:
            continue
        if len(ENGLISH_HINT_RE.findall(cleaned[:8000])) < 10:
            continue
        return cand, cleaned
    return None


def write_cleaned_srt(target, cleaned_text):
    srt_path = target.with_name(f'{target.stem}.en.srt')
    tmp_srt = target.with_name(f'.{target.stem}.infuse-compat.tmp.srt')
    try:
        tmp_srt.write_text(cleaned_text, encoding='utf-8')
        os.chmod(tmp_srt, 0o644)
        os.replace(tmp_srt, srt_path)
        return srt_path
    except Exception:
        tmp_srt.unlink(missing_ok=True)
        return None


def import_bundled_subtitle(source_path, target, dry_run=False):
    if has_english_sidecar(target):
        return None
    found = find_bundled_english_srt(source_path)
    if not found:
        return None
    cand, cleaned = found
    if dry_run:
        return cand
    return write_cleaned_srt(target, cleaned)


def extract_subtitle(source, target, sub_index):
    if has_english_sidecar(target):
        return None
    tmp_srt = target.with_name(f'.{target.stem}.infuse-compat.tmp.srt')
    ffmpeg = resolve_tool('ffmpeg')
    try:
        subprocess.run(
            [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
             '-i', str(source), '-map', f'0:{sub_index}', '-c:s', 'srt', str(tmp_srt)],
            check=True,
            capture_output=True,
            text=True,
        )
        if tmp_srt.stat().st_size > 0:
            raw = tmp_srt.read_text(encoding='utf-8-sig', errors='replace')
            cleaned, count = clean_srt_text(raw)
            tmp_srt.unlink(missing_ok=True)
            if count > 0:
                return write_cleaned_srt(target, cleaned)
            return None
        tmp_srt.unlink(missing_ok=True)
        return None
    except Exception:
        tmp_srt.unlink(missing_ok=True)
        return None


def verify_output(tmp_path, expected_duration):
    out_probe = probe_media(tmp_path)
    out_streams = out_probe.get('streams') or []
    video = next((s for s in out_streams if s.get('codec_type') == 'video'), None)
    if not video or (video.get('codec_name') or '').lower() != 'h264':
        raise RuntimeError('Output verification failed: missing h264 video stream')
    if (video.get('pix_fmt') or '').lower() not in COMPAT_PIX_FMTS:
        raise RuntimeError(f'Output verification failed: unexpected pix_fmt {video.get("pix_fmt")}')
    audios = [s for s in out_streams if s.get('codec_type') == 'audio']
    if any((s.get('codec_name') or '').lower() != 'aac' for s in audios):
        raise RuntimeError('Output verification failed: non-aac audio stream present')
    out_duration = float((out_probe.get('format') or {}).get('duration') or 0.0)
    if expected_duration > 0:
        tolerance = max(5.0, expected_duration * 0.02)
        if abs(out_duration - expected_duration) > tolerance:
            raise RuntimeError(f'Output duration mismatch: {out_duration:.1f}s vs {expected_duration:.1f}s')


def convert_file(path, dry_run=False, source_path=None):
    path = Path(path)
    if not path.is_file() or path.name.startswith('.'):
        return {'status': 'skipped', 'reason': 'missing', 'path': str(path)}
    try:
        probe = probe_media(path)
        plan = plan_conversion(path, probe)
    except Exception as exc:
        result = {'status': 'failed', 'path': str(path), 'error': str(exc)}
        log_event(result)
        return result
    if plan is None:
        imported_sub = import_bundled_subtitle(source_path, path, dry_run=dry_run)
        if imported_sub is None and not dry_run:
            sub_idx = pick_english_subtitle(probe.get('streams') or [])
            if sub_idx is not None:
                imported_sub = extract_subtitle(path, path, sub_idx)
        if imported_sub is not None:
            result = {
                'status': 'would_import_sub' if dry_run else 'subtitle_imported',
                'path': str(path),
                'imported_sub': str(imported_sub),
            }
            if not dry_run:
                log_event(result)
            return result
        return {'status': 'skipped', 'reason': 'compatible', 'path': str(path)}
    summary = {
        'source': str(plan['source']),
        'target': str(plan['target']),
        'video': 'copy' if plan['copy_video'] else f"{plan['video_codec']}->h264_videotoolbox",
        'audio': 'copy' if plan['copy_audio'] else f"{','.join(plan['audio_codecs']) or 'none'}->aac_at",
        'extract_en_sub': plan['subtitle_index'] is not None,
    }
    if dry_run:
        return {'status': 'would_convert', **summary}

    target = plan['target']
    tmp_path = target.with_name(f'.{target.stem}.infuse-compat.tmp.mp4')
    ffmpeg = resolve_tool('ffmpeg')
    extracted_sub = import_bundled_subtitle(source_path, target, dry_run=False)
    if extracted_sub is None and plan['subtitle_index'] is not None:
        extracted_sub = extract_subtitle(path, target, plan['subtitle_index'])

    cmd = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(path),
           '-map', f"0:{plan['video_index']}"]
    for idx in plan['audio_indices']:
        cmd.extend(['-map', f'0:{idx}'])
    cmd.extend(['-sn', '-dn'])
    if plan['copy_video']:
        cmd.extend(['-c:v', 'copy'])
    else:
        cmd.extend(['-c:v', 'h264_videotoolbox', '-q:v', '65', '-pix_fmt', 'yuv420p', '-tag:v', 'avc1'])
    if plan['audio_indices']:
        if plan['copy_audio']:
            cmd.extend(['-c:a', 'copy'])
        else:
            cmd.extend(['-c:a', 'aac_at', '-ac', '2', '-ar', '48000', '-b:a', '192k'])
    cmd.extend(['-movflags', '+faststart', '-f', 'mp4', str(tmp_path)])

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        verify_output(tmp_path, plan['duration'])
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
        if target != path:
            path.unlink(missing_ok=True)
        result = {'status': 'converted', **summary, 'extracted_sub': str(extracted_sub) if extracted_sub else None}
        log_event(result)
        return result
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        result = {'status': 'failed', **summary, 'error': detail}
        log_event(result)
        return result


def send_request(url, payload, headers, method='POST'):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15):
        pass


def notify_services(radarr_movie_id=None, sonarr_series_id=None, refresh_all_arr=False, notify_bazarr=False):
    try:
        radarr_cfg = ROOT / 'state/radarr/config.xml'
        if radarr_cfg.is_file() and (radarr_movie_id or refresh_all_arr):
            key = ET.parse(radarr_cfg).findtext('ApiKey')
            payload = {'name': 'RefreshMovie', 'movieIds': [int(radarr_movie_id)]} if radarr_movie_id else {'name': 'RefreshMovie'}
            send_request('http://127.0.0.1:7878/api/v3/command', payload,
                         {'X-Api-Key': key, 'Content-Type': 'application/json'})
    except Exception as exc:
        log_event({'status': 'notify_error', 'service': 'radarr', 'error': str(exc)})

    try:
        sonarr_cfg = ROOT / 'state/sonarr/config.xml'
        if sonarr_cfg.is_file() and (sonarr_series_id or refresh_all_arr):
            key = ET.parse(sonarr_cfg).findtext('ApiKey')
            payload = {'name': 'RescanSeries', 'seriesId': int(sonarr_series_id)} if sonarr_series_id else {'name': 'RescanSeries'}
            send_request('http://127.0.0.1:8989/api/v3/command', payload,
                         {'X-Api-Key': key, 'Content-Type': 'application/json'})
    except Exception as exc:
        log_event({'status': 'notify_error', 'service': 'sonarr', 'error': str(exc)})

    if notify_bazarr and (radarr_movie_id or sonarr_series_id):
        try:
            bazarr_cfg = ROOT / 'state/bazarr/config/config.yaml'
            if bazarr_cfg.is_file():
                match = re.search(
                    r'^auth:\s*\n(?:[ \t]+.*\n)*?[ \t]+apikey:\s*(\S+)',
                    bazarr_cfg.read_text(encoding='utf-8'),
                    re.M,
                )
                if match:
                    key = match.group(1).strip("'\"")
                    if radarr_movie_id:
                        qs = urllib.parse.urlencode({'radarrid': int(radarr_movie_id), 'action': 'scan-disk'})
                        send_request(f'http://127.0.0.1:6767/api/movies?{qs}', None, {'X-API-KEY': key}, method='PATCH')
                    if sonarr_series_id:
                        qs = urllib.parse.urlencode({'seriesid': int(sonarr_series_id), 'action': 'scan-disk'})
                        send_request(f'http://127.0.0.1:6767/api/series?{qs}', None, {'X-API-KEY': key}, method='PATCH')
        except Exception as exc:
            log_event({'status': 'notify_error', 'service': 'bazarr', 'error': str(exc)})

    try:
        auth_path = ROOT / 'state/jellyfin-auth.json'
        if auth_path.is_file():
            token = json.loads(auth_path.read_text(encoding='utf-8'))['token']
            send_request('http://127.0.0.1:8096/Library/Refresh', None,
                         {'Authorization': f'MediaBrowser Token="{token}"'})
    except Exception as exc:
        log_event({'status': 'notify_error', 'service': 'jellyfin', 'error': str(exc)})


def process_paths(paths, dry_run=False, radarr_movie_id=None, sonarr_series_id=None,
                  refresh_all_arr=False, source_paths=None):
    lock_path = ROOT / 'state/infuse-compat.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    results = []
    sources = list(source_paths or [])
    with lock_path.open('a+', encoding='utf-8') as lock_file:
        if not dry_run:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        for idx, path in enumerate(paths):
            src = sources[idx] if idx < len(sources) else None
            results.append(convert_file(path, dry_run=dry_run, source_path=src))
    changed = [r for r in results if r['status'] in ('converted', 'subtitle_imported')]
    sub_added = any(r.get('extracted_sub') or r.get('imported_sub') for r in changed)
    if changed and not dry_run:
        notify_services(
            radarr_movie_id=radarr_movie_id,
            sonarr_series_id=sonarr_series_id,
            refresh_all_arr=refresh_all_arr,
            notify_bazarr=sub_added,
        )
    return results


def collect_media_files(directory):
    found = []
    for root, _, files in os.walk(directory):
        for name in sorted(files):
            if name.startswith('.'):
                continue
            p = Path(root) / name
            if p.suffix.lower() in VIDEO_EXTS:
                found.append(p)
    return found


def handle_arr_hook(env):
    radarr_event = env.get('radarr_eventtype', '')
    sonarr_event = env.get('sonarr_eventtype', '')
    if radarr_event == 'Test' or sonarr_event == 'Test':
        resolve_tool('ffmpeg')
        resolve_tool('ffprobe')
        log_event({'status': 'test_ok', 'source': 'radarr' if radarr_event else 'sonarr'})
        return 0

    paths = []
    source_paths = []
    radarr_id = None
    sonarr_id = None
    if radarr_event in ('Download', 'Upgrade'):
        movie_path = env.get('radarr_moviefile_path', '').strip()
        if movie_path:
            paths.append(movie_path)
            source_paths.append(env.get('radarr_moviefile_sourcepath', '').strip())
        radarr_id = env.get('radarr_movie_id', '').strip() or None
    elif sonarr_event in ('Download', 'Upgrade', 'ImportComplete'):
        multi = env.get('sonarr_episodefile_paths', '').strip()
        single = env.get('sonarr_episodefile_path', '').strip()
        if multi:
            paths.extend(p for p in multi.split('|') if p.strip())
            multi_src = env.get('sonarr_episodefile_sourcepaths', '').strip()
            if multi_src:
                source_paths.extend(p for p in multi_src.split('|'))
        elif single:
            paths.append(single)
            source_paths.append(env.get('sonarr_episodefile_sourcepath', '').strip())
        sonarr_id = env.get('sonarr_series_id', '').strip() or None
    else:
        return 0

    if not paths:
        return 0

    cmd = [sys.executable, str(Path(__file__).resolve()), '--worker']
    for p in paths:
        cmd.extend(['--file', p])
    if any(source_paths):
        for sp in source_paths:
            cmd.extend(['--source-path', sp])
    if radarr_id:
        cmd.extend(['--radarr-movie-id', radarr_id])
    if sonarr_id:
        cmd.extend(['--sonarr-series-id', sonarr_id])

    subprocess.Popen(
        cmd,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    log_event({'status': 'queued', 'paths': paths, 'radarr_movie_id': radarr_id, 'sonarr_series_id': sonarr_id})
    return 0


def main():
    parser = argparse.ArgumentParser(description='Ensure media files direct-play in Infuse Free (MP4/H.264/AAC).')
    parser.add_argument('--file', action='append', dest='files', help='Convert a specific media file')
    parser.add_argument('--source-path', action='append', dest='source_paths', help='Original download path for bundled subtitle lookup')
    parser.add_argument('--scan', action='append', dest='scan_dirs', help='Scan directory recursively and convert incompatible files')
    parser.add_argument('--dry-run', action='store_true', help='Report planned conversions without modifying files')
    parser.add_argument('--worker', action='store_true', help='Internal detached worker mode')
    parser.add_argument('--radarr-movie-id', default=None)
    parser.add_argument('--sonarr-series-id', default=None)
    args = parser.parse_args()

    if not args.files and not args.scan_dirs and not args.worker:
        sys.exit(handle_arr_hook(os.environ))

    paths = [Path(p) for p in (args.files or [])]
    for directory in args.scan_dirs or []:
        paths.extend(collect_media_files(Path(directory)))

    results = process_paths(
        paths,
        dry_run=args.dry_run,
        radarr_movie_id=args.radarr_movie_id,
        sonarr_series_id=args.sonarr_series_id,
        refresh_all_arr=bool(args.scan_dirs),
        source_paths=args.source_paths,
    )
    if not args.worker:
        summary = {
            'total': len(results),
            'converted': sum(1 for r in results if r['status'] == 'converted'),
            'would_convert': sum(1 for r in results if r['status'] == 'would_convert'),
            'skipped': sum(1 for r in results if r['status'] == 'skipped'),
            'failed': sum(1 for r in results if r['status'] == 'failed'),
            'items': [r for r in results if r['status'] != 'skipped'],
        }
        print(json.dumps(summary, indent=2))
        if summary['failed'] > 0:
            sys.exit(1)


if __name__ == '__main__':
    main()
