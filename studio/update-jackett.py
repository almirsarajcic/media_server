#!/usr/bin/env python3
"""Safe external Jackett updater for Mac Studio; runs under media-server lifecycle control."""
import argparse
import datetime
import fcntl
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request

ROOT = pathlib.Path.home() / '.local/share/media-server'
GITHUB_API = 'https://api.github.com/repos/Jackett/Jackett/releases/latest'
ASSET_NAME = 'Jackett.Binaries.macOSARM64.tar.gz'
VERSION_RE = re.compile(r'^v\d+\.\d+\.\d+$')
MAX_ARCHIVE_BYTES = 250 * 1024 * 1024


def current_version(root=ROOT):
    state_file = root / 'state/jackett-version.json'
    if state_file.exists():
        try:
            ver = json.loads(state_file.read_text()).get('version')
            if isinstance(ver, str) and VERSION_RE.match(ver):
                return ver
        except (OSError, ValueError):
            pass
    log_file = root / 'state/jackett/Jackett/log.txt'
    if log_file.exists():
        matches = re.findall(r'Starting Jackett (v\d+\.\d+\.\d+)', log_file.read_text(errors='replace'))
        if matches:
            return matches[-1]
    return None


def fetch_latest_release():
    req = urllib.request.Request(
        GITHUB_API,
        headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'media-server-jackett-updater'},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise RuntimeError('GitHub release metadata exceeded size limit')
    data = json.loads(raw)
    tag = data.get('tag_name', '')
    if not VERSION_RE.match(tag):
        raise RuntimeError(f'Unexpected Jackett release tag: {tag!r}')
    assets = [a for a in data.get('assets', []) if a.get('name') == ASSET_NAME]
    if len(assets) != 1:
        raise RuntimeError(f'Expected 1 {ASSET_NAME} asset, found {len(assets)}')
    url = assets[0].get('browser_download_url', '')
    if not url.startswith('https://github.com/Jackett/Jackett/releases/download/'):
        raise RuntimeError(f'Unexpected Jackett download URL: {url!r}')
    return {'version': tag, 'url': url, 'published_at': data.get('published_at')}


def safe_extract(archive_path, dest_dir):
    dest = pathlib.Path(dest_dir).resolve()
    with tarfile.open(archive_path, 'r:gz') as tf:
        for member in tf.getmembers():
            member_path = (dest / member.name).resolve()
            if not str(member_path).startswith(str(dest) + os.sep) and member_path != dest:
                raise RuntimeError(f'Unsafe archive path: {member.name}')
            if member.issym() or member.islnk():
                target = (member_path.parent / member.linkname).resolve()
                if not str(target).startswith(str(dest) + os.sep) and target != dest:
                    raise RuntimeError(f'Unsafe archive symlink: {member.name} -> {member.linkname}')
        tf.extractall(dest)
    candidate = dest / 'Jackett'
    binary = candidate / 'jackett'
    if not binary.is_file():
        raise RuntimeError('Extracted archive missing Jackett/jackett executable')
    binary.chmod(binary.stat().st_mode | 0o111)
    return candidate


def download_archive(url, dest_path):
    subprocess.run(
        ['curl', '--fail', '--silent', '--show-error', '--location',
         '--proto', '=https', '--proto-redir', '=https',
         '--connect-timeout', '20', '--max-time', '180',
         '--max-filesize', str(MAX_ARCHIVE_BYTES),
         '--output', str(dest_path), url],
        check=True,
        timeout=200,
    )


def media_control(action, root=ROOT):
    subprocess.run(
        [str(root / 'media-server'), 'control', '--service', 'jackett', '--action', action],
        check=True,
        timeout=150,
    )


def wait_jackett_healthy(timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn = None
        try:
            conn = http.client.HTTPConnection('127.0.0.1', 9117, timeout=5)
            conn.request('GET', '/UI/Login')
            resp = conn.getresponse()
            resp.read()
            if resp.status < 500:
                return True
        except Exception:
            pass
        finally:
            if conn is not None:
                conn.close()
        time.sleep(1.5)
    return False


def is_intentionally_stopped(root=ROOT):
    status_path = root / 'state/status.json'
    if not status_path.exists():
        return False
    try:
        status = json.loads(status_path.read_text())
        return bool(((status.get('services') or {}).get('jackett') or {}).get('intentional_stop'))
    except (OSError, ValueError):
        return False


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.next')
    tmp.write_text(json.dumps(value, indent=2) + '\n')
    tmp.chmod(0o600)
    os.replace(tmp, path)


def run_update(root=ROOT, check_only=False):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    installed = current_version(root)
    if is_intentionally_stopped(root):
        return {'checked_at': now, 'status': 'skipped', 'reason': 'jackett intentionally stopped',
                'installed': installed}
    latest = fetch_latest_release()
    target = latest['version']
    if installed == target:
        return {'checked_at': now, 'status': 'up_to_date', 'installed': installed, 'latest': target}
    if check_only:
        return {'checked_at': now, 'status': 'update_available', 'installed': installed, 'latest': target}

    apps_dir = root / 'apps'
    live_dir = apps_dir / 'Jackett'
    prev_dir = apps_dir / 'Jackett.previous'
    stage_dir = pathlib.Path(tempfile.mkdtemp(prefix='.jackett-stage-', dir=apps_dir))
    swapped = False
    try:
        archive = stage_dir / ASSET_NAME
        download_archive(latest['url'], archive)
        extracted = safe_extract(archive, stage_dir)
        subprocess.run(['xattr', '-dr', 'com.apple.quarantine', str(extracted)],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        media_control('stop', root=root)
        if prev_dir.exists():
            shutil.rmtree(prev_dir)
        if live_dir.exists():
            os.replace(live_dir, prev_dir)
        os.replace(extracted, live_dir)
        swapped = True

        media_control('start', root=root)
        if not wait_jackett_healthy(timeout=35):
            raise RuntimeError('Jackett did not become healthy after update')

        save_json(root / 'state/jackett-version.json', {
            'version': target, 'previous_version': installed, 'updated_at': now,
        })
        result = {'checked_at': now, 'status': 'updated', 'from': installed, 'to': target}
        save_json(root / 'checks/jackett-update/last.json', result)
        return result
    except Exception as error:
        rolled_back = False
        if swapped and prev_dir.exists():
            try:
                try:
                    media_control('stop', root=root)
                except Exception:
                    pass
                failed_dir = apps_dir / 'Jackett.failed'
                if failed_dir.exists():
                    shutil.rmtree(failed_dir)
                if live_dir.exists():
                    os.replace(live_dir, failed_dir)
                os.replace(prev_dir, live_dir)
                media_control('start', root=root)
                rolled_back = wait_jackett_healthy(timeout=35)
            except Exception:
                rolled_back = False
        result = {'checked_at': now, 'status': 'failed', 'from': installed, 'to': target,
                  'error': f'{type(error).__name__}: {error}', 'rolled_back': rolled_back}
        save_json(root / 'checks/jackett-update/last.json', result)
        raise RuntimeError(json.dumps(result)) from error
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Only check if an update is available')
    args = parser.parse_args()
    lock_path = ROOT / 'state/jackett-update.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run_update(root=ROOT, check_only=args.check)
        print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
