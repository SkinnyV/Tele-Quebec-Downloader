"""Manage downloader dependencies using only the Python standard library.

Installations are explicit, keep tools next to the application, and never
mutate global Python packages (launcher runs from a local virtualenv).
"""
from __future__ import annotations

import importlib.metadata
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

BASE = Path(__file__).resolve().parent
FFMPEG_URL = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
YTDLP_URL = 'https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe'
PYTHON_PACKAGES = ('requests', 'beautifulsoup4', 'playwright', 'pillow')
TOOLS = ('Python libraries', 'Playwright Chromium', 'yt-dlp', 'FFmpeg / FFprobe')
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def local_binary(name):
    for suffix in ('.exe', ''):
        candidate = BASE / (name + suffix)
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name) or ''


def _version_command(cmd):
    try:
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=8,
                                encoding='utf-8', errors='replace', creationflags=CREATE_NO_WINDOW)
        if result.returncode == 0:
            return (result.stdout or result.stderr).splitlines()[0][:72]
    except (OSError, subprocess.TimeoutExpired, IndexError):
        pass
    return ''


def chromium_status():
    try:
        import playwright.sync_api
        with playwright.sync_api.sync_playwright() as p:
            path = Path(p.chromium.executable_path)
            return ('Installed', str(path.parent.name)) if path.is_file() else ('Missing', 'Browser not downloaded')
    except Exception:
        return ('Missing', 'Install Playwright first')


def statuses():
    details = []
    missing = []
    for name in PYTHON_PACKAGES:
        try:
            details.append(f'{name} {importlib.metadata.version(name)}')
        except importlib.metadata.PackageNotFoundError:
            missing.append(name)
    result = {'Python libraries': ('Missing' if missing else 'Installed',
                                   'Missing: ' + ', '.join(missing) if missing else ', '.join(details))}
    result['Playwright Chromium'] = chromium_status()
    yt = local_binary('yt-dlp')
    result['yt-dlp'] = ('Installed', _version_command([yt, '--version']) or 'Detected') if yt else ('Missing', 'Not installed')
    ff, fp = local_binary('ffmpeg'), local_binary('ffprobe')
    if ff and fp:
        version = _version_command([ff, '-version'])
        result['FFmpeg / FFprobe'] = ('Installed', version or 'Detected')
    else:
        result['FFmpeg / FFprobe'] = ('Missing', 'Missing: ' + ', '.join(n for n,p in (('ffmpeg',ff), ('ffprobe',fp)) if not p))
    return result


def _download(url, dest, report):
    report('Downloading: ' + url)
    req = urllib.request.Request(url, headers={'User-Agent': 'TeleQuebec-Downloader/1.0'})
    with urllib.request.urlopen(req, timeout=60) as response, dest.open('wb') as output:
        shutil.copyfileobj(response, output, length=1024 * 1024)
    if dest.stat().st_size == 0:
        raise RuntimeError('The server returned an empty download.')


def install(name, report=print):
    if name == 'Python libraries':
        args = [sys.executable, '-m', 'pip', 'install', '--upgrade', *PYTHON_PACKAGES]
        report('Installing/updating Python packages...')
        _run(args, report)
    elif name == 'Playwright Chromium':
        try:
            importlib.metadata.version('playwright')
        except importlib.metadata.PackageNotFoundError:
            install('Python libraries', report)
        report('Installing/updating Playwright Chromium...')
        _run([sys.executable, '-m', 'playwright', 'install', 'chromium'], report)
    elif name == 'yt-dlp':
        if sys.platform == 'win32':
            with tempfile.TemporaryDirectory(dir=BASE) as td:
                temp = Path(td) / 'yt-dlp.exe'
                _download(YTDLP_URL, temp, report)
                if not _version_command([str(temp), '--version']):
                    raise RuntimeError('Downloaded yt-dlp could not run.')
                os.replace(temp, BASE / 'yt-dlp.exe')
            report('Installed yt-dlp.exe')
        else:
            _run([sys.executable, '-m', 'pip', 'install', '--upgrade', 'yt-dlp'], report)
            report('yt-dlp installed into the current Python environment.')
    elif name == 'FFmpeg / FFprobe':
        if sys.platform != 'win32':
            raise RuntimeError('Automatic FFmpeg download is Windows-only. Install FFmpeg using your OS package manager.')
        with tempfile.TemporaryDirectory(dir=BASE) as td:
            zip_path = Path(td) / 'ffmpeg.zip'
            _download(FFMPEG_URL, zip_path, report)
            with zipfile.ZipFile(zip_path) as z:
                for executable in ('ffmpeg.exe', 'ffprobe.exe'):
                    matches = [n for n in z.namelist() if n.lower().endswith('/bin/' + executable)]
                    if not matches:
                        raise RuntimeError(f'{executable} is absent from the FFmpeg archive.')
                    temporary_exe = Path(td) / executable
                    with z.open(matches[0]) as src, temporary_exe.open('wb') as dst:
                        shutil.copyfileobj(src, dst)
                    if not _version_command([str(temporary_exe), '-version']):
                        raise RuntimeError(f'{executable} could not run.')
                    os.replace(temporary_exe, BASE / executable)
        report('Installed FFmpeg and FFprobe')
    else:
        raise ValueError('Unknown tool: ' + name)


def _run(args, report):
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding='utf-8', errors='replace',
                               creationflags=CREATE_NO_WINDOW)
    for line in process.stdout:
        if line.strip():
            report(line.rstrip())
    if process.wait() != 0:
        raise RuntimeError(f'Command exited with code {process.returncode}')
