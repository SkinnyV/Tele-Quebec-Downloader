"""Télé-Québec episode downloader GUI.

Downloads publicly accessible, non-DRM HLS videos from Télé-Québec episode URLs.
Does not decrypt DRM or bypass access controls. See README for setup.
"""
from __future__ import annotations

import json
import unicodedata
import uuid
import os
import queue
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from tkinter import Tk, Text, Menu, END, StringVar, BooleanVar, Toplevel, filedialog, messagebox, ttk
from urllib.parse import parse_qs, urlparse, urljoin

from series_discovery import discover, is_series, url_kind
import tools_manager

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36'
HEADERS = {'User-Agent': UA}


def sanitize(value: str, default='Unknown') -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', str(value or '')).strip(' .')
    value = re.sub(r'\s+', ' ', value)
    return value[:140] or default


def is_telequebec(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ('https', 'http') and (parsed.hostname or '').lower() in ('telequebec.tv', 'www.telequebec.tv')


def objects_in_jsonld(obj):
    if isinstance(obj, list):
        for part in obj:
            yield from objects_in_jsonld(part)
    elif isinstance(obj, dict):
        if '@graph' in obj:
            yield from objects_in_jsonld(obj['@graph'])
        yield obj


def name_from(value):
    if isinstance(value, dict):
        return value.get('name', '')
    return str(value or '')


@dataclass
class Episode:
    url: str
    show: str = ''
    title: str = ''
    description: str = ''
    artwork: str = ''
    season: int | None = None
    number: int | None = None
    year: str = ''
    year_source: str = ''

    def base_name(self):
        """Show.S00E00.Episode.Title.YEAR.VIDEO.AUDIO.WebDL[-ReleaseName]"""
        def dots(value):
            # Preserve accented letters and numbers; collapse punctuation to dots.
            value = unicodedata.normalize('NFC', str(value or ''))
            value = re.sub(r'[^\w]+', '.', value, flags=re.UNICODE)
            return value.strip('.')[:125] or 'Unknown'
        se = f'S{self.season:02d}E{self.number:02d}' if self.season is not None and self.number is not None else 'S00E00'
        year = self.year if re.fullmatch(r'\d{4}', str(self.year)) else '0000'
        return f'{dots(self.show)}.{se}.{dots(self.title or "Episode")}.{year}'


def metadata(url: str) -> Episode:
    parsed = urlparse(url)
    match = re.search(r'/regarder/([^/]+)/(\d+)/(\d+)', parsed.path, re.I)
    ep = Episode(url=url)
    if match:
        ep.show = match.group(1).replace('-', ' ').title()
        ep.season, ep.number = int(match.group(2)), int(match.group(3))
    else:
        slug = parsed.path.strip('/').split('/')[-1]
        ep.show = slug.replace('-', ' ').title() if slug else 'Télé-Québec'
    import requests
    from bs4 import BeautifulSoup
    resp = requests.get(url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, 'html.parser')
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            raw = json.loads(node.string or node.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        for data in objects_in_jsonld(raw):
            types = data.get('@type', [])
            types = [types] if isinstance(types, str) else types
            if not set(types).intersection({'VideoObject', 'Episode', 'TVEpisode'}):
                continue
            ep.title = ep.title or name_from(data.get('name') or data.get('headline'))
            ep.description = ep.description or str(data.get('description') or '')
            art = data.get('thumbnailUrl') or data.get('image')
            if isinstance(art, list):
                art = art[0] if art else None
            if isinstance(art, dict):
                art = art.get('url')
            ep.artwork = ep.artwork or str(art or '')
            series_name = name_from(data.get('partOfSeries') or data.get('isPartOf'))
            if series_name:
                ep.show = series_name
            published = str(data.get('datePublished') or data.get('uploadDate') or '')
            if re.match(r'^\d{4}', published):
                ep.year = published[:4]
                ep.year_source = 'publication'
            season_obj = data.get('partOfSeason')
            season_val = season_obj.get('seasonNumber') if isinstance(season_obj, dict) else None
            for attr, val in (('season', season_val), ('number', data.get('episodeNumber'))):
                if getattr(ep, attr) is None:
                    try:
                        setattr(ep, attr, int(val))
                    except (TypeError, ValueError):
                        pass
    def og(property_name):
        tag = soup.find('meta', attrs={'property': property_name})
        return tag.get('content', '') if tag else ''
    ep.title = ep.title or og('og:title') or (soup.title.get_text(strip=True) if soup.title else '')
    ep.description = ep.description or og('og:description')
    ep.artwork = ep.artwork or og('og:image')
    if ep.title and (' | ' in ep.title or ' - Télé-Québec' in ep.title):
        ep.title = re.split(r'\s+[|]\s+|\s+-\s+Télé-Québec', ep.title)[0]
    return ep



class CapturedSources(list):
    """HLS/DASH URLs, plus pages recognized by a service-specific yt-dlp extractor."""
    def __init__(self, manifests=(), player_urls=()):
        super().__init__(manifests)
        self.player_urls = list(player_urls)


def _manifest_urls_from_json(payload):
    """Read source URLs from playback metadata, without inventing signed links."""
    manifests, players = [], []
    def walk(node, depth=0):
        if depth > 12:
            return
        if isinstance(node, dict):
            # Skip DRM-marked source entries, while still inspecting siblings.
            drm_marked = any(k in node for k in (
                'key_systems', 'keySystems', 'drm_license_url', 'license_url'))
            for key, value in node.items():
                if isinstance(value, str) and not drm_marked and key.lower() in (
                    'src', 'url', 'stream_url', 'streamurl', 'media_url', 'manifest',
                    'manifesturl', 'hls', 'dash', 'file', 'playerurl', 'player_url'):
                    url = value.strip()
                    path = urlparse(url).path.lower()
                    if url.startswith('https://') or url.startswith('http://'):
                        if re.search(r'\.(?:m3u8|mpd)(?:$|[/?])', path):
                            manifests.append(url)
                        elif re.search(r'video\.telequebec\.tv/player(?:-live)?/\d+', url, re.I) or (
                            'players.brightcove.net' in urlparse(url).netloc.lower()
                            and 'videoId=' in url):
                            players.append(url)
                elif isinstance(value, (dict, list)):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for val in node[:150]:
                walk(val, depth + 1)
    walk(payload)
    return list(dict.fromkeys(manifests)), list(dict.fromkeys(players))


def _hls_audio_references(manifest_url, body):
    """Discover audio renditions explicitly referenced in an HLS master playlist."""
    found = []
    if not body or '#EXTM3U' not in body[:200]:
        return found
    for line in body.splitlines():
        if line.startswith('#EXT-X-MEDIA:') and re.search(r'\bTYPE=AUDIO\b', line, re.I):
            matched = re.search(r'\bURI="([^"]+)"', line)
            if matched:
                found.append(urljoin(manifest_url, matched.group(1)))
    return found


def install_context_menu(widget, read_only=False):
    """Native-feeling Windows right-click menu for Tk Text and ttk.Entry fields."""
    menu = Menu(widget, tearoff=0)
    if not read_only:
        menu.add_command(label='Cut', command=lambda: widget.event_generate('<<Cut>>'))
    menu.add_command(label='Copy', command=lambda: widget.event_generate('<<Copy>>'))
    if not read_only:
        menu.add_command(label='Paste', command=lambda: widget.event_generate('<<Paste>>'))
    menu.add_separator()
    def select_all():
        if isinstance(widget, Text):
            widget.tag_add('sel', '1.0', 'end-1c')
        else:
            widget.selection_range(0, 'end')
        widget.focus_set()
    menu.add_command(label='Select all', command=select_all)
    def popup(event):
        widget.focus_set()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return 'break'
    widget.bind('<Button-3>', popup)
    return menu


def capture_hls(page_url: str, log, is_stopped, visible=False, timeout_seconds=25):
    """Collect HLS/DASH manifests and supported embedded Brightcove/Télé-Québec players.

    The old version only captured .m3u8 URLs from segment requests, which can
    omit alternate audio. We also collect playback-API JSON and iframe players.
    """
    from playwright.sync_api import sync_playwright
    found, players, playback_responses, hls_responses = [], [], [], []

    def add_manifest(url):
        if url and url not in found:
            found.append(url)

    def add_player(url):
        if url and url not in players:
            players.append(url)

    def consider(url):
        if not url:
            return
        parsed = urlparse(url)
        host = (parsed.hostname or '').lower()
        path = parsed.path.lower()
        if re.search(r'/player(?:-live)?/\d+', path) and host == 'video.telequebec.tv':
            add_player(url)
        if host == 'players.brightcove.net' and '/index.html' in path and 'videoId=' in url:
            add_player(url)
        if 'metrics.brightcove.com' in host:
            for candidate in parse_qs(parsed.query).get('media_url', []):
                if re.search(r'\.(?:m3u8|mpd)(?:$|[/?])', urlparse(candidate).path.lower()):
                    add_manifest(candidate)
        if re.search(r'\.(?:m3u8|mpd)(?:$|[/?])', path) and not host.startswith('metrics.'):
            add_manifest(url)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not visible)
        context = browser.new_context(user_agent=UA, viewport={'width': 1366, 'height': 860})
        page = context.new_page()

        def on_response(response):
            consider(response.url)
            parsed = urlparse(response.url)
            host = (parsed.hostname or '').lower()
            path = parsed.path.lower()
            content_type = (response.headers.get('content-type') or '').lower()
            if re.search(r'\.m3u8(?:$|[/?])', path):
                if len(hls_responses) < 30:
                    hls_responses.append(response)
            if ('json' in content_type and
                (host.endswith('telequebec.tv') or host.endswith('tele.quebec') or
                 host.endswith('brightcove.com')) and
                any(part in path for part in ('video', 'stream', 'asset', 'playback', 'player'))):
                if len(playback_responses) < 50:
                    playback_responses.append(response)

        page.on('request', lambda request: consider(request.url))
        page.on('response', on_response)
        try:
            page.goto(page_url, wait_until='domcontentloaded', timeout=30000)
            for selector in ('#didomi-notice-agree-button', 'button:has-text("Accepter")',
                             'button:has-text("Tout accepter")'):
                try:
                    loc = page.locator(selector).first
                    if loc.is_visible(timeout=600):
                        loc.click(timeout=1500)
                        break
                except Exception:
                    pass
            for selector in ('button[aria-label*="Lecture"]', 'button[aria-label*="Play"]',
                             '.vjs-big-play-button'):
                try:
                    loc = page.locator(selector).first
                    if loc.is_visible(timeout=500):
                        loc.click(timeout=1300)
                        break
                except Exception:
                    pass
            first_found_at = None
            for tick in range(timeout_seconds * 2):
                if is_stopped():
                    raise InterruptedError('Stopped')
                if (found or players) and first_found_at is None:
                    first_found_at = tick
                if first_found_at is not None and tick - first_found_at >= 20:
                    break
                page.wait_for_timeout(500)

            for frame in page.frames:
                consider(frame.url)
            # Parse captured playback data. This often references a master
            # playlist that the browser itself never requests.
            for response in playback_responses:
                try:
                    payload = response.json()
                    new_manifests, new_players = _manifest_urls_from_json(payload)
                    for candidate in new_manifests:
                        add_manifest(candidate)
                    for candidate in new_players:
                        add_player(candidate)
                except Exception:
                    continue
            for response in hls_responses:
                try:
                    for audio_url in _hls_audio_references(response.url, response.text()):
                        add_manifest(audio_url)
                except Exception:
                    continue
        finally:
            browser.close()
    if not found and not players:
        raise RuntimeError('No HLS/DASH or supported player source detected. The show may use another player or DRM.')
    log(f'Captured {len(found)} HLS/DASH manifest URL(s) and {len(players)} player URL(s).')
    if playback_responses:
        log(f'Inspected {len(playback_responses)} player/playback metadata response(s) for additional stream URLs.')
    def order(url):
        path = urlparse(url).path.lower()
        return (0 if 'master' in path else 1 if any(x in path for x in ('playlist', 'manifest')) else 2)
    found.sort(key=order)
    return CapturedSources(found, players)


def tool_path(tool):
    # Executables in the same directory as the .py are supported too.
    folder = Path(__file__).resolve().parent
    for filename in (tool + '.exe', tool):
        candidate = folder / filename
        if candidate.is_file():
            return str(candidate)
    return shutil.which(tool) or ''


def season_folder_name(ep: Episode) -> str:
    """Use the available episode publication year as the season-folder year.

    The site does not always provide an original season release year; do not
    invent one. A missing year is shown explicitly as 0000.
    """
    season = ep.season if ep.season is not None else 0
    year = ep.year if re.fullmatch(r'\d{4}', str(ep.year)) else '0000'
    return f'Season {season} ({year})'


def output_path_for(ep: Episode, root: Path, organize: bool = True):
    """Series/season links get Show/Season X (YEAR); direct episode links go to root.

    Existing matches are checked across both layouts to avoid duplicate downloads.
    """
    show_dir = root / sanitize(ep.show, 'Télé-Québec')
    season_dir = show_dir / season_folder_name(ep)
    prefix = ep.base_name()
    # Recognize files made by older releases (with WebDL-SkinnyV) as well as
    # the new optional user-defined release suffix.
    for folder in (root, season_dir, show_dir):
        matches = [m for m in folder.glob(prefix + '.*.mkv')
                   if '.NOAUDIO.' not in m.name.upper()]
        if matches:
            return matches[0], True
    # Different publication years may have produced different season folder names.
    if show_dir.is_dir():
        for folder in show_dir.glob('Season *'):
            if folder.is_dir():
                matches = [m for m in folder.glob(prefix + '.*.mkv')
                           if '.NOAUDIO.' not in m.name.upper()]
                if matches:
                    return matches[0], True
    target_dir = season_dir if organize else root
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f'{prefix}.__pending__.mkv', False


def codec_labels(video, audio):
    """Label codecs from probed bitstreams; never imply the encoder is known."""
    v = video.lower()
    a = audio.lower() if audio else ''
    v_labels = {'h264': 'H264', 'hevc': 'H265', 'h265': 'H265',
                'av1': 'AV1', 'vp9': 'VP9', 'vp8': 'VP8', 'mpeg2video': 'MPEG2'}
    a_labels = {'aac': 'AAC', 'ac3': 'AC3', 'eac3': 'EAC3', 'opus': 'OPUS',
                'mp3': 'MP3', 'flac': 'FLAC', 'vorbis': 'VORBIS', 'pcm_s16le': 'PCM'}
    def clean(value):
        return re.sub(r'[^A-Za-z0-9]', '', value).upper() or 'NONE'
    return v_labels.get(v, clean(v)), a_labels.get(a, clean(a)) if a else 'NOAUDIO'


def run_command(args, log, is_stopped, set_process):
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors='replace', encoding='utf-8', bufsize=1,
                            creationflags=flags)
    set_process(proc)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if is_stopped():
                proc.terminate()
                raise InterruptedError('Stopped')
            line = line.rstrip()
            if line:
                log(line)
        code = proc.wait()
        if code != 0:
            raise RuntimeError(f'{Path(args[0]).name} exited with code {code}')
    finally:
        set_process(None)


def probe_format_tags(path: Path) -> dict[str, str]:
    """Read container-wide Matroska metadata, including the archival year tags."""
    probe = tool_path('ffprobe')
    if not probe:
        raise RuntimeError('ffprobe is required to verify the MKV metadata.')
    result = subprocess.run(
        [probe, '-v', 'error', '-show_entries', 'format_tags', '-of', 'json', str(path)],
        capture_output=True, text=True, encoding='utf-8', errors='replace',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError('ffprobe metadata check failed: ' + result.stderr[-600:])
    return json.loads(result.stdout).get('format', {}).get('tags', {})


def year_metadata_args(ep: Episode) -> list[str]:
    """Write an explicit year and standard Matroska release-date tag.

    Prefer the episode year already obtained from the website; avoid emitting
    a fictional release year of 0000 if no valid year was provided.
    """
    if not re.fullmatch(r'(?:19|20)\d{2}', str(ep.year)):
        return []
    return ['-metadata', f'YEAR={ep.year}',
            '-metadata', f'DATE_RELEASED={ep.year}',
            '-metadata', f'DATE={ep.year}',
            '-metadata', f'YEAR_SOURCE={ep.year_source or "unspecified"}']


def retag_existing_year(path: Path, ep: Episode, log, is_stopped, set_process) -> bool:
    """Upgrade the year tags on a completed MKV without fetching it again.

    Remux streams by copying, verify the result, then atomically replace the file.
    If the year is unknown or the required tags already exist, leave it alone.
    """
    args = year_metadata_args(ep)
    if not args:
        return False
    before = {k.upper(): str(v) for k, v in probe_format_tags(path).items()}
    if all(before.get(key) == ep.year for key in ('YEAR', 'DATE_RELEASED', 'DATE')):
        return False
    ff = tool_path('ffmpeg')
    if not ff:
        raise RuntimeError('FFmpeg is required to update the existing MKV year tags.')
    old_streams = probe_streams(path)
    temp = path.with_name(path.stem + '.__year_update_' + uuid.uuid4().hex[:8] + '.mkv')
    log(f'Updating year tags on existing file without re-downloading: {path.name}')
    try:
        cmd = [ff, '-hide_banner', '-loglevel', 'error', '-y', '-i', str(path),
               '-map', '0', '-map_metadata', '0', '-c', 'copy']
        # Keep subtitles disabled, even when an old file had inappropriate flags.
        for i, _ in enumerate(x for x in old_streams if x.get('codec_type') == 'subtitle'):
            cmd += [f'-disposition:s:{i}', '0']
        cmd += args + ['-f', 'matroska', '-default_mode', 'passthrough', str(temp)]
        run_command(cmd, log, is_stopped, set_process)
        after = probe_streams(temp)
        def media_signature(streams):
            return [(x.get('codec_type'), x.get('codec_name')) for x in streams]
        if media_signature(after) != media_signature(old_streams):
            raise RuntimeError('Existing file year update changed the stream inventory; original preserved.')
        tags = {k.upper(): str(v) for k, v in probe_format_tags(temp).items()}
        if not all(tags.get(key) == ep.year for key in ('YEAR', 'DATE_RELEASED', 'DATE')):
            raise RuntimeError('Existing file year update failed to verify Matroska year tags.')
        for sub in (x for x in after if x.get('codec_type') == 'subtitle'):
            if sub.get('disposition', {}).get('default') or sub.get('disposition', {}).get('forced'):
                raise RuntimeError('Existing file year update failed subtitle disposition check.')
        os.replace(temp, path)
        log(f'Existing file updated: YEAR / DATE_RELEASED / DATE = {ep.year} '
            f'(source: {ep.year_source or "unspecified"}).')
        return True
    finally:
        temp.unlink(missing_ok=True)


def probe_streams(path: Path) -> list[dict]:
    probe = tool_path('ffprobe')
    if not probe:
        raise RuntimeError('ffprobe is required to verify all audio/subtitle tracks.')
    result = subprocess.run([probe, '-v', 'error', '-show_streams', '-of', 'json', str(path)],
                            capture_output=True, text=True, encoding='utf-8', errors='replace',
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError('ffprobe failed: ' + result.stderr[-600:])
    return json.loads(result.stdout).get('streams', [])


def _format_quality(fmt):
    def num(key):
        try:
            return float(fmt.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
    return (num('height'), num('width'), num('fps'), num('tbr'), num('abr'))


def _audio_identity(fmt, source_url):
    """Group quality variants, but keep independent unlabelled media playlists."""
    language = str(fmt.get('language') or 'und').lower()
    note = ' '.join(str(fmt.get(k) or '') for k in ('format_note', 'format', 'name')).lower()
    role = ('description' if 'descrip' in note else
            'commentary' if 'comment' in note else 'main')
    channels = str(fmt.get('audio_channels') or 'unknown')
    if language == 'und' and role == 'main' and channels == 'unknown':
        # Unknown tracks in different manifests may be different languages.
        return ('unknown', source_url)
    return (language, role, channels)



def probe_remote_manifest_audio(url, page_url, timeout=12):
    """FFprobe a manifest when yt-dlp exposes no audio metadata.

    Some valid audio-only media playlists are not labelled as audio by yt-dlp.
    Stream contents are probed directly; no content is downloaded to a file.
    """
    probe = tool_path('ffprobe')
    if not probe or not re.search(r'\.(?:m3u8|mpd)(?:$|[/?])', urlparse(url).path.lower()):
        return []
    cmd = [probe, '-v', 'error', '-rw_timeout', '8000000', '-user_agent', UA,
           '-headers', f'Referer: {page_url}\r\n', '-probesize', '1000000',
           '-analyzeduration', '2000000', '-show_streams', '-of', 'json', url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=timeout,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            return []
        return [stream for stream in json.loads(result.stdout).get('streams', [])
                if stream.get('codec_type') == 'audio']
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []


def select_formats(yt: str, streams: list[str], page_url: str, log, is_stopped=lambda: False):
    """Resolve direct player metadata first, then inspect individually captured manifests.

    The site-specific yt-dlp extractor and Brightcove player can expose audio
    groups that are absent from the video media playlists requested by Chrome.
    """
    videos, audios, inspected = [], [], []
    errors = []
    player_urls = list(getattr(streams, 'player_urls', []))
    candidates = list(dict.fromkeys(player_urls + list(streams) + [page_url]))
    for index, stream in enumerate(candidates[:35], start=1):
        if is_stopped():
            raise InterruptedError('Stopped')
        source_type = ('embedded-player' if stream in player_urls else
                       'episode-page' if stream == page_url else 'manifest')
        cmd = [yt, '--ignore-config', '--dump-single-json', '--no-download', '--no-playlist',
               '--referer', page_url, '--user-agent', UA, stream]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                                  errors='replace', timeout=50,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if proc.returncode:
                errors.append(f'Source {index} ({source_type}): yt-dlp extraction failed: '
                              + re.sub(r'https?://\S+', '[URL]', proc.stderr.strip()[-160:]))
                continue
            info = json.loads(proc.stdout)
            formats = [f for f in (info.get('formats') or []) if not f.get('has_drm')]
            # On a single URL, yt-dlp can return one stand-alone format rather than formats[].
            if not formats and info.get('url') and info.get('format_id'):
                formats = [info]
            found_v = [f for f in formats if f.get('vcodec') not in (None, 'none')]
            found_a = [f for f in formats if f.get('vcodec') in (None, 'none')
                       and f.get('acodec') not in (None, 'none')]
            combined = [f for f in found_v if f.get('acodec') not in (None, 'none')]
            subs = info.get('subtitles') or {}
            automatic = info.get('automatic_captions') or {}
            log(f'Source {index} ({source_type}): {len(found_v)} video format(s), '
                f'{len(found_a)} audio-only, {len(combined)} combined A/V, '
                f'{len(subs) + len(automatic)} subtitle language(s).')
            inspected.append({'url': stream, 'info': info, 'index': index,
                              'subtitle_count': len(subs) + len(automatic)})
            videos.extend({'source': stream, 'format': f, 'info': info, 'index': index}
                          for f in found_v if f.get('format_id'))
            audios.extend({'source': stream, 'format': f, 'info': info, 'index': index}
                          for f in found_a if f.get('format_id'))
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f'Source {index} ({source_type}): {str(exc)[-180:]}')
    if errors:
        for message in errors:
            log('Inspection warning: ' + message)
    if not videos:
        raise RuntimeError('No usable unencrypted video rendition discovered. '
                           'See source inspection lines above.')

    # Avoid downloading the same audio URL twice when it is present in a master
    # and an individually requested media playlist.
    by_uri = {}
    for candidate in audios:
        fmt = candidate['format']
        uri = fmt.get('url') or candidate['source']
        if uri not in by_uri or _format_quality(fmt) > _format_quality(by_uri[uri]['format']):
            by_uri[uri] = candidate
    best_audio = {}
    for candidate in by_uri.values():
        fmt = candidate['format']
        key = _audio_identity(fmt, candidate['source'])
        if key not in best_audio or _format_quality(fmt) > _format_quality(best_audio[key]['format']):
            best_audio[key] = candidate
    selected_audio = list(best_audio.values())
    video = max(videos, key=lambda row: _format_quality(row['format']))
    video_has_audio = video['format'].get('acodec') not in (None, 'none')
    if not selected_audio and not video_has_audio:
        alternatives = [f for f in videos if f['format'].get('acodec') not in (None, 'none')]
        if alternatives:
            donor = dict(max(alternatives, key=lambda row: _format_quality(row['format'])))
            donor['audio_donor'] = True
            selected_audio.append(donor)
            log('No standalone audio found; preserving the highest-resolution video '
                'and obtaining audio from a combined A/V rendition.')
        else:
            manifest_candidates = [u for u in streams if
                                   re.search(r'\.(?:m3u8|mpd)(?:$|[/?])', urlparse(u).path.lower())]
            log(f'No audio advertised by yt-dlp. FFprobe will inspect '
                f'{min(len(manifest_candidates), 12)} manifest(s) for unlabelled audio.')
            for source in manifest_candidates[:12]:
                if is_stopped():
                    raise InterruptedError('Stopped')
                detected = probe_remote_manifest_audio(source, page_url)
                if detected:
                    selected_audio.append({'source': source, 'index': 0,
                        'format': {'format_id': 'ffprobe-audio', 'vcodec': 'none',
                                   'acodec': detected[0].get('codec_name') or 'unknown',
                                   'audio_channels': detected[0].get('channels')},
                        'direct_audio': True})
                    log(f'FFprobe found {len(detected)} audio stream(s) in a manifest '
                        'not recognized as audio by yt-dlp.')
            if not selected_audio:
                log('WARNING: No source advertises or probes as audio. Downloading '
                    'one video candidate for verification; it will NOT be marked complete without audio.')
    subtitle_source = max(inspected, key=lambda row: row['subtitle_count']) if inspected else None
    vfmt = video['format']
    log(f"Selected highest video: {int(_format_quality(vfmt)[0]) or '?'}p, "
        f"format {vfmt.get('format_id')} (source {video['index']}).")
    log(f'Selected {len(selected_audio)} distinct audio rendition(s). '
        f'Video format reports embedded audio: {video_has_audio}.')
    for row in selected_audio:
        fmt = row['format']
        log(f"  Audio source {row['index']}: format={fmt.get('format_id')}; "
            f"language={fmt.get('language') or 'und'}; "
            f"codec={fmt.get('acodec') or 'unknown'}; "
            f"channels={fmt.get('audio_channels') or 'unknown'}")
    return {'video': video, 'audios': selected_audio,
            'subtitle_source': subtitle_source, 'inspected': inspected,
            'all_candidates': candidates}


def _downloaded_file(stem: Path) -> Path:
    """Find exactly the final media file produced by yt-dlp for this prefix."""
    candidates = [p for p in stem.parent.glob(stem.name + '.*')
                  if p.is_file() and p.suffix.lower() in
                  {'.mkv', '.mka', '.mp4', '.m4a', '.aac', '.mp3', '.webm', '.opus', '.ts'}]
    if len(candidates) != 1:
        raise RuntimeError(f'Expected one media file for {stem.name}, got {len(candidates)}: '
                           + ', '.join(x.name for x in candidates))
    return candidates[0]

def external_subtitle_files(path: Path):
    """Return subtitle sidecars produced by yt-dlp for one unique download stem."""
    supported = {'.vtt', '.srt', '.ass', '.ssa'}
    prefix = path.stem + '.'
    return sorted((f for f in path.parent.glob(path.stem + '.*')
                   if f.is_file() and f.name.startswith(prefix)
                   and f.suffix.lower() in supported), key=lambda f: f.name)


def subtitle_language(path: Path, stem: str) -> tuple[str, str]:
    marker = path.name[len(stem) + 1: -len(path.suffix)]
    lang = (marker.split('.')[0] if marker else 'und').lower()
    aliases = {'fr': 'fra', 'fr-ca': 'fra', 'en': 'eng', 'en-us': 'eng',
               'es': 'spa', 'de': 'deu', 'it': 'ita', 'pt': 'por'}
    return aliases.get(lang, lang.split('-')[0] or 'und'), marker or 'und'


def download_episode(url, output_root, log, is_stopped, set_process, visible=False, subtitles=True, artwork=True, hints=None, organize=True, release_name=''):
    log(f'Checking episode: {url}')
    ep = metadata(url)
    hints = hints or {}
    if hints.get('season') is not None:
        ep.season = hints['season']
    if hints.get('number') is not None:
        ep.number = hints['number']
    if hints.get('title') and (not ep.title or ep.title.lower().startswith('télé-québec') or ep.title.casefold() == ep.show.casefold() or ep.title.casefold().startswith(ep.show.casefold() + ' |')):
        ep.title = hints['title']
    if not ep.year:
        log('WARNING: episode year unavailable; using 0000, not an invented year.')
    output, already = output_path_for(ep, output_root, organize=organize)
    if already:
        if retag_existing_year(output, ep, log, is_stopped, set_process):
            return 'Done', ep
        log(f'Already exists — skipped: {output}')
        return 'Skipped', ep
    log(f'Found: {ep.show} / {ep.title} / {ep.season=} / {ep.number=}')
    streams = capture_hls(url, log, is_stopped, visible)
    log('Player manifest URLs captured. Inspecting separate video and audio renditions...')
    yt = tool_path('yt-dlp')
    if not yt:
        raise RuntimeError('yt-dlp.exe is missing (put it beside this script or in PATH).')
    ff = tool_path('ffmpeg')
    if not ff:
        raise RuntimeError('ffmpeg.exe is missing (put it beside this script or in PATH).')
    plan = select_formats(yt, streams, url, log, is_stopped)
    video_item = plan['video']
    source_info = video_item['info']
    stream = video_item['source']
    # A format ID is meaningful ONLY within its own manifest. Download standalone
    # audio renditions separately and combine using FFmpeg stream copying.
    token = uuid.uuid4().hex[:10]
    temp_stem = output.with_name(output.stem + f'.__download_{token}__')
    temp_output = Path(str(temp_stem) + '.mkv')
    temp_template = str(temp_stem) + '.%(ext)s'
    cmd = [yt, '--ignore-config', '--newline', '--no-playlist', '--no-overwrites',
           '--concurrent-fragments', '5', '--referer', url, '--user-agent', UA,
           '--merge-output-format', 'mkv', '--remux-video', 'mkv',
           '--audio-multistreams', '-f', str(video_item['format']['format_id']),
           '-o', temp_template]
    if subtitles:
        cmd += ['--write-subs', '--write-auto-subs', '--sub-langs', 'all',
                '--sub-format', 'vtt/srt/ass/best']
    cmd += [stream]
    log('Downloading selected highest-resolution video rendition...')
    run_command(cmd, log, is_stopped, set_process)
    if not temp_output.exists():
        raise RuntimeError('yt-dlp did not produce expected video MKV. See activity log.')
    before = probe_streams(temp_output)
    videos = [x for x in before if x.get('codec_type') == 'video' and
              not x.get('disposition', {}).get('attached_pic')]
    audios = [x for x in before if x.get('codec_type') == 'audio']
    subs = [x for x in before if x.get('codec_type') == 'subtitle']
    log(f'FFprobe downloaded video: {len(videos)} video stream(s), {len(audios)} audio stream(s), '        f'{len(subs)} subtitle stream(s).')
    if not videos:
        raise RuntimeError(f'Downloaded file has no video; retained: {temp_output}')

    external_audio = []
    for index, item in enumerate(plan['audios'], 1):
        stem = temp_output.with_name(temp_stem.name + f'.__audio_{index}__')
        if item.get('direct_audio'):
            # FFprobe found audio, although yt-dlp could not classify the manifest.
            # Remux audio directly from its original HLS/DASH stream, no encoding.
            audio_cmd = [ff, '-hide_banner', '-loglevel', 'error', '-y',
                         '-rw_timeout', '8000000', '-user_agent', UA,
                         '-headers', f'Referer: {url}\r\n',
                         '-i', item['source'], '-map', '0:a', '-vn',
                         '-c:a', 'copy', '-f', 'matroska', str(stem) + '.mka']
            log(f'Copying audio directly from unlabelled manifest {index}/{len(plan["audios"])}...')
        else:
            audio_cmd = [yt, '--ignore-config', '--newline', '--no-playlist',
                         '--no-overwrites', '--concurrent-fragments', '5',
                         '--referer', url, '--user-agent', UA,
                         '-f', str(item['format']['format_id']),
                         '-o', str(stem) + '.%(ext)s', item['source']]
            log(f'Downloading audio rendition {index}/{len(plan["audios"])} '
                f'from source {item["index"]}...')
        run_command(audio_cmd, log, is_stopped, set_process)
        file = _downloaded_file(stem)
        tracks = probe_streams(file)
        n_audio = sum(x.get('codec_type') == 'audio' for x in tracks)
        if not n_audio:
            raise RuntimeError(f'Audio rendition {index} produced no audio stream: {file}. '
                               'Incomplete files retained for diagnosis.')
        donor_video = any(x.get('codec_type') == 'video' and
                          not x.get('disposition', {}).get('attached_pic') for x in tracks)
        if donor_video and not item.get('audio_donor'):
            raise RuntimeError(f'Audio rendition {index} unexpectedly includes video: {file}')
        if donor_video:
            log('Combined rendition used as audio donor; only its audio will be muxed.')
        external_audio.append((file, item, n_audio))

    # yt-dlp may provide subtitles only on the master manifest and not on the
    # video media playlist. Request the source advertising the most subtitles.
    subtitle_source = plan['subtitle_source']
    if subtitles and subtitle_source and subtitle_source['subtitle_count'] and subtitle_source['url'] != stream:
        sub_cmd = [yt, '--ignore-config', '--newline', '--no-playlist',
                   '--skip-download', '--write-subs', '--write-auto-subs',
                   '--sub-langs', 'all', '--sub-format', 'vtt/srt/ass/best',
                   '--referer', url, '--user-agent', UA,
                   '-o', temp_template, subtitle_source['url']]
        log('Retrieving subtitles from separate manifest...')
        run_command(sub_cmd, log, is_stopped, set_process)

    sidecars = external_subtitle_files(temp_output) if subtitles else []
    subtitle_infos = [x['info'] for x in plan['inspected']]
    subtitle_keys = set().union(*(set(i.get('subtitles') or {}) |
                                  set(i.get('automatic_captions') or {})
                                  for i in subtitle_infos)) if subtitle_infos else set()
    log(f'Subtitle sidecars ready: {len(sidecars)}; '
        f'advertised language keys: {sorted(subtitle_keys)}')
    if subtitles and subtitle_keys and not (sidecars or subs):
        raise RuntimeError('Subtitles were advertised but no subtitle files were retrieved. '
                           'Incomplete files retained; see yt-dlp log.')
    if not audios and not external_audio:
        log('Audio diagnosis: none of the extracted player, playback API, or manifest candidates supplied an audio stream.')
        raise RuntimeError('FFprobe confirms no audio in the downloaded video and no separate audio stream was found. '
                           'Incomplete video retained; no silent output marked Done.')
    if len(external_audio) != len(plan['audios']):
        raise RuntimeError('One or more advertised audio renditions were not downloaded.')
    final_audio = audios + [t for file, item, n in external_audio
                             for t in probe_streams(file) if t.get('codec_type') == 'audio']
    video_label, audio_label = codec_labels(videos[0].get('codec_name', ''), final_audio[0].get('codec_name', '') if final_audio else '')
    # Keep the metadata value intact, but make a filesystem-safe filename suffix.
    release_name = str(release_name or '').strip()
    filename_tag = re.sub(r'[<>:\"/\\|?*\x00-\x1f]+', '', release_name)
    filename_tag = re.sub(r'\s+', '.', filename_tag).strip(' .-')[:80]
    suffix = f'-{filename_tag}' if filename_tag else ''
    output = output.parent / f'{ep.base_name()}.{video_label}.{audio_label}.WebDL{suffix}.mkv'
    if output.exists():
        log(f'Already downloaded: {output.name} (discarding duplicate temporary download)')
        temp_output.unlink(missing_ok=True)
        return 'Skipped', ep
    log(f'Downloaded streams: {len(videos)} video, {len(final_audio)} audio, {len(subs)} embedded subtitles.')
    if is_stopped():
        raise InterruptedError('Stopped')
    tagged = output.with_name(output.stem + '.__tagged__.mkv')
    cover = output.with_name(output.stem + '.__cover__.jpg')
    metadata_file = output.with_name(output.stem + '.__metadata__.json')
    try:
        if artwork and ep.artwork:
            try:
                import requests
                img = requests.get(ep.artwork, headers=HEADERS, timeout=20)
                img.raise_for_status()
                from io import BytesIO
                from PIL import Image
                Image.open(BytesIO(img.content)).convert('RGB').save(cover, 'JPEG', quality=92)
            except Exception as exc:
                log(f'WARNING: Thumbnail not available: {exc}')
        else:
            log('WARNING: Source did not provide a thumbnail.')
        structured = {'source_episode_url': url, 'source_manifest_url': stream,
                      'audio_manifest_urls': [item['source'] for item in plan['audios']],
                      'show': ep.show, 'episode_title': ep.title,
                      'description': ep.description, 'season_number': ep.season,
                      'episode_number': ep.number, 'year': ep.year,
                      'year_source': ep.year_source, 'thumbnail_url': ep.artwork,
                      'source_extractor_metadata': source_info}
        metadata_file.write_text(json.dumps(structured, ensure_ascii=False, indent=2), encoding='utf-8')
        cmd = [ff, '-hide_banner', '-loglevel', 'error', '-y', '-i', str(temp_output)]
        for afile, item, n in external_audio:
            cmd += ['-i', str(afile)]
        for subfile in sidecars:
            cmd += ['-i', str(subfile)]
        cmd += ['-map', '0']
        for index in range(len(external_audio)):
            cmd += ['-map', f'{index + 1}:a']
        for index in range(len(sidecars)):
            cmd += ['-map', f'{index + 1 + len(external_audio)}:0']
        cmd += ['-map_metadata', '0', '-c', 'copy',
                '-metadata', f'title={ep.title}', '-metadata', f'SHOW={ep.show}',
                '-metadata', f'description={ep.description}', '-metadata', f'comment={ep.description}',
                '-metadata', f'SERIES={ep.show}', '-metadata', f'EPISODE_ID={ep.season}x{ep.number}',
                '-metadata', f'SOURCE_URL={url}', '-metadata', f'ENCODED_BY={release_name}']
        # Label alternate audio renditions, preserving language when yt-dlp
        # provided it (the source media streams may not contain language tags).
        input_audio_count = len(audios)
        for index, (afile, item, n) in enumerate(external_audio):
            fmt = item['format']
            lang = fmt.get('language') or 'und'
            for nested in range(n):
                cmd += [f'-metadata:s:a:{input_audio_count}', f'language={lang}']
                input_audio_count += 1
        for index, path in enumerate(sidecars, start=len(subs)):
            language, original = subtitle_language(path, temp_output.stem)
            cmd += [f'-metadata:s:s:{index}', f'language={language}',
                    f'-metadata:s:s:{index}', f'title={original}']
        # Use the standardized Matroska DATE_RELEASED field (recognized by
        # players/libraries) as well as the more generic YEAR and DATE tags.
        # The original year may be unknown: never write 0000 as a release year.
        cmd += year_metadata_args(ep)
        if ep.season is not None:
            cmd += ['-metadata', f'SEASON_NUMBER={ep.season}']
        if ep.number is not None:
            cmd += ['-metadata', f'EPISODE_SORT={ep.number}']
        # Clear default and forced dispositions individually. MKV muxer passthrough
        # keeps all subtitle tracks off until manually selected by the player.
        for i in range(len(subs) + len(sidecars)):
            cmd += [f'-disposition:s:{i}', '0']
        cmd += ['-f', 'matroska', '-default_mode', 'passthrough']
        if cover.exists():
            cmd += ['-attach', str(cover), '-metadata:s:t:0', 'mimetype=image/jpeg',
                    '-metadata:s:t:0', 'filename=cover.jpg']
        cmd += ['-attach', str(metadata_file)]
        attach_index = 1 if cover.exists() else 0
        cmd += [f'-metadata:s:t:{attach_index}', 'mimetype=application/json',
                f'-metadata:s:t:{attach_index}', 'filename=episode-metadata.json', str(tagged)]
        run_command(cmd, log, is_stopped, set_process)
        after = probe_streams(tagged)
        if year_metadata_args(ep):
            tags = {key.upper(): str(value) for key, value in probe_format_tags(tagged).items()}
            for key in ('YEAR', 'DATE_RELEASED', 'DATE'):
                if tags.get(key) != ep.year:
                    raise RuntimeError(f'MKV year metadata verification failed: {key} is '
                                       f'{tags.get(key)!r}, expected {ep.year!r}. '
                                       'Original download preserved.')
            log(f'Verified MKV year metadata: YEAR={ep.year}, DATE_RELEASED={ep.year}, '
                f'DATE={ep.year} (source: {ep.year_source or "unspecified"}).')
        else:
            log('Year not available from episode metadata; no false release year written.')
        def tracks(items, t):
            return [x for x in items if x.get('codec_type') == t]
        if len(tracks(after, 'audio')) != len(final_audio) or len(tracks(after, 'subtitle')) != len(subs) + len(sidecars):
            raise RuntimeError('Mux verification failed: an audio or subtitle track is missing. Original download preserved.')
        for sub in tracks(after, 'subtitle'):
            disposition = sub.get('disposition', {})
            if disposition.get('default') or disposition.get('forced'):
                raise RuntimeError('Mux verification failed: subtitle still marked default/forced.')
        if cover.exists() and not any(x.get('tags', {}).get('filename') == 'cover.jpg' and
                                      (x.get('codec_type') == 'attachment' or x.get('disposition', {}).get('attached_pic')) for x in after):
            raise RuntimeError('Cover attachment verification failed.')
        if not any(x.get('codec_type') == 'attachment' and x.get('tags', {}).get('filename') == 'episode-metadata.json' for x in after):
            raise RuntimeError('Metadata attachment verification failed.')
        os.replace(tagged, output)
        temp_output.unlink(missing_ok=True)
        for sidecar in sidecars:
            sidecar.unlink(missing_ok=True)
        for afile, _, _ in external_audio:
            afile.unlink(missing_ok=True)
        log(f'Verified: {len(final_audio)} audio, {len(subs) + len(sidecars)} embedded subtitles '
            '(none default/forced); metadata and cover attached where available.')
        return 'Done', ep
    except Exception:
        log(f'Original download retained at {temp_output}; inspect incomplete mux {tagged} if present.')
        raise
    finally:
        cover.unlink(missing_ok=True)
        metadata_file.unlink(missing_ok=True)



class TeleQuebecApp:
    def __init__(self, root):
        self.root = root
        root.title('Télé-Québec Downloader v1.0.0')
        root.geometry('940x735')
        root.minsize(760, 580)
        self.events = queue.Queue()
        self.items = []
        self.stop_event = threading.Event()
        self.worker = None
        self.current_proc = None
        self.output_var = StringVar(value=str(Path.home() / 'Videos' / 'Tele-Quebec'))
        self.release_name_var = StringVar(value='')
        self.status_var = StringVar(value='Ready — paste a series, season or episode URL.')
        self.visible_var = BooleanVar(value=False)
        self.subs_var = BooleanVar(value=True)
        self.art_var = BooleanVar(value=True)
        self._build()
        root.after(100, self.drain_events)
        root.protocol('WM_DELETE_WINDOW', self.on_close)

    def _build(self):
        pad = ttk.Frame(self.root, padding=12)
        pad.pack(fill='both', expand=True)
        title_bar = ttk.Frame(pad)
        title_bar.pack(fill='x')
        ttk.Label(title_bar, text='Télé-Québec Downloader v1.0.0', font=('Segoe UI', 17, 'bold')).pack(side='left')
        ttk.Button(title_bar, text='Tools & Dependencies…', command=self.open_tools).pack(side='right')
        ttk.Label(pad, text='Paste series, season or episode URLs (one per line). Start downloads scans automatically.').pack(anchor='w', pady=(3, 8))
        self.url_text = Text(pad, height=4, wrap='word', font=('Consolas', 10))
        self.url_text.pack(fill='x')
        install_context_menu(self.url_text)
        buttons = ttk.Frame(pad)
        buttons.pack(fill='x', pady=7)
        ttk.Button(buttons, text='Add URLs', command=self.add_urls).pack(side='left')
        self.scan_btn = ttk.Button(buttons, text='Scan series / season', command=self.scan_series)
        self.scan_btn.pack(side='left', padx=7)
        ttk.Button(buttons, text='Import .txt', command=self.import_txt).pack(side='left', padx=7)
        ttk.Button(buttons, text='Remove selected', command=self.remove_selected).pack(side='left')
        ttk.Button(buttons, text='Clear queue', command=self.clear_queue).pack(side='left', padx=7)
        self.tree = ttk.Treeview(pad, columns=('select', 'url', 'status'), show='headings', height=9, selectmode='extended')
        self.tree.heading('select', text='Download')
        self.tree.column('select', width=75, anchor='center')
        self.tree.heading('url', text='Télé-Québec URL')
        self.tree.heading('status', text='Status')
        self.tree.column('url', width=565)
        self.tree.column('status', width=120, anchor='center')
        self.tree.pack(fill='both', expand=True, pady=(2, 8))
        self.tree.bind('<Double-1>', self.toggle_selected)
        select_buttons = ttk.Frame(pad)
        select_buttons.pack(fill='x')
        ttk.Button(select_buttons, text='Select all', command=lambda: self.select_all(True)).pack(side='left')
        ttk.Button(select_buttons, text='Deselect all', command=lambda: self.select_all(False)).pack(side='left', padx=6)
        ttk.Label(select_buttons, text='Double-click a row to toggle downloading.').pack(side='left', padx=12)
        out = ttk.Frame(pad)
        out.pack(fill='x', pady=3)
        ttk.Label(out, text='Save to:').pack(side='left')
        output_entry = ttk.Entry(out, textvariable=self.output_var)
        output_entry.pack(side='left', fill='x', expand=True, padx=7)
        install_context_menu(output_entry)
        ttk.Button(out, text='Browse…', command=self.choose_dir).pack(side='left')
        release_row = ttk.Frame(pad)
        release_row.pack(fill='x', pady=(4, 2))
        ttk.Label(release_row, text='Release name:').pack(side='left')
        release_entry = ttk.Entry(release_row, textvariable=self.release_name_var)
        release_entry.pack(side='left', fill='x', expand=True, padx=7)
        install_context_menu(release_entry)
        ttk.Label(release_row, text='Used after “-” in filename and as MKV ENCODED_BY tag').pack(side='left')
        options = ttk.Frame(pad)
        options.pack(fill='x', pady=(7, 8))
        ttk.Label(options, text='All audio + subtitles; subtitles off by default').pack(side='left')
        ttk.Label(options, text='Cover + metadata embedded').pack(side='left', padx=15)
        ttk.Checkbutton(options, text='Show browser (troubleshooting)', variable=self.visible_var).pack(side='left')
        controls = ttk.Frame(pad)
        controls.pack(fill='x', pady=4)
        self.start_btn = ttk.Button(controls, text='Start downloads', command=self.start)
        self.start_btn.pack(side='left')
        self.stop_btn = ttk.Button(controls, text='Stop', command=self.stop, state='disabled')
        self.stop_btn.pack(side='left', padx=8)
        ttk.Label(controls, textvariable=self.status_var).pack(side='left', padx=8)
        self.bar = ttk.Progressbar(pad, mode='determinate', maximum=1)
        self.bar.pack(fill='x', pady=(5, 7))
        ttk.Label(pad, text='Activity log').pack(anchor='w')
        self.log_box = Text(pad, height=10, wrap='word', state='disabled', font=('Consolas', 9))
        self.log_box.pack(fill='both', expand=True)
        install_context_menu(self.log_box, read_only=True)

    def open_tools(self):
        if getattr(self, 'tools_window', None) and self.tools_window.winfo_exists():
            self.tools_window.lift()
            return
        window = Toplevel(self.root)
        self.tools_window = window
        window.title('Tools & Dependencies')
        window.geometry('790x390')
        window.minsize(650, 330)
        body = ttk.Frame(window, padding=12)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='Installed tools and components', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
        ttk.Label(body, text='Select a component to install or update. Downloads happen only when you click a button.').pack(anchor='w', pady=4)
        tree = ttk.Treeview(body, columns=('component','state','details'), show='headings', height=5, selectmode='extended')
        for col, width in (('component', 155), ('state', 90), ('details', 505)):
            tree.heading(col, text=col.title())
            tree.column(col, width=width)
        tree.pack(fill='x', pady=8)
        for name in tools_manager.TOOLS:
            tree.insert('', END, iid=name, values=(name, 'Checking…', ''))
        buttons = ttk.Frame(body)
        buttons.pack(fill='x')
        refresh_button = ttk.Button(buttons, text='Check installed', command=lambda: refresh())
        refresh_button.pack(side='left')
        missing_button = ttk.Button(buttons, text='Install missing', command=lambda: run_install([n for n,(st,_) in latest.items() if st != 'Installed']))
        missing_button.pack(side='left', padx=8)
        update_button = ttk.Button(buttons, text='Install / Update selected', command=lambda: run_install(list(tree.selection())))
        update_button.pack(side='left')
        note = StringVar(value='Checking your system…')
        ttk.Label(body, textvariable=note).pack(anchor='w', pady=(10,4))
        logbox = Text(body, height=6, wrap='word', state='disabled', font=('Consolas', 9))
        logbox.pack(fill='both', expand=True)
        events = queue.Queue()
        latest = {}
        busy = False

        def refresh():
            nonlocal latest
            if busy:
                return
            latest = tools_manager.statuses()
            for name, (state, details) in latest.items():
                tree.item(name, values=(name, state, details))
            missing = sum(state != 'Installed' for state, _ in latest.values())
            note.set('All dependencies installed.' if not missing else f'{missing} component(s) missing.')

        def run_install(names):
            nonlocal busy
            if busy:
                return
            if self.worker and self.worker.is_alive():
                messagebox.showwarning('Downloads active', 'Stop the download queue before changing tools.', parent=window)
                return
            if not names:
                messagebox.showinfo('Tools', 'Nothing selected or missing.', parent=window)
                return
            busy = True
            for b in (refresh_button, missing_button, update_button):
                b.config(state='disabled')
            note.set('Installing / updating…')
            def worker():
                for name in tools_manager.TOOLS:
                    if name not in names:
                        continue
                    events.put(('message', '--- ' + name + ' ---'))
                    try:
                        tools_manager.install(name, lambda line: events.put(('message', line)))
                        events.put(('message', 'Done: ' + name))
                    except Exception as exc:
                        events.put(('message', 'ERROR (' + name + '): ' + str(exc)))
                events.put(('complete', None))
            threading.Thread(target=worker, daemon=True).start()

        def drain():
            nonlocal busy
            if not window.winfo_exists():
                return
            try:
                while True:
                    kind, content = events.get_nowait()
                    if kind == 'message':
                        logbox.config(state='normal')
                        logbox.insert(END, content + '\n')
                        logbox.see(END)
                        logbox.config(state='disabled')
                    else:
                        busy = False
                        for b in (refresh_button, missing_button, update_button):
                            b.config(state='normal')
                        refresh()
            except queue.Empty:
                pass
            window.after(150, drain)
        refresh()
        drain()

    def log(self, message):
        self.events.put(('log', str(message)))

    def add_urls(self):
        data = self.url_text.get('1.0', END)
        count = 0
        existing = {entry['url'] for entry in self.items}
        for line in data.splitlines():
            url = line.strip()
            if not url or url.startswith('#') or url in existing:
                continue
            if not is_telequebec(url):
                self.log(f'Ignoring non-Télé-Québec URL: {url}')
                continue
            kind = url_kind(url)
            if not kind:
                self.log(f'Unsupported Télé-Québec URL format: {url}')
                continue
            scan_target = kind in ('Series', 'Season')
            iid = self.tree.insert('', END, values=('—' if scan_target else 'Yes', url, kind if scan_target else 'Queued'))
            self.items.append({'id': iid, 'url': url, 'status': kind if scan_target else 'Queued', 'selected': not scan_target, 'hints': {}, 'kind': kind, 'organize': False})
            existing.add(url)
            count += 1
        self.url_text.delete('1.0', END)
        self.status_var.set(f'{len(self.items)} URL(s) listed; {count} added. Ready to scan or download.')

    def toggle_selected(self, event):
        if self.worker and self.worker.is_alive():
            return
        iid = self.tree.identify_row(event.y)
        for item in self.items:
            if item['id'] == iid and item.get('kind') == 'Episode':
                item['selected'] = not item['selected']
                self.tree.item(iid, values=('Yes' if item['selected'] else 'No', item['url'], item['status']))
                break

    def select_all(self, select):
        if self.worker and self.worker.is_alive():
            return
        for item in self.items:
            if item.get('kind') == 'Episode':
                item['selected'] = select
                self.tree.item(item['id'], values=('Yes' if select else 'No', item['url'], item['status']))

    def scan_series(self):
        if self.worker and self.worker.is_alive():
            return
        self.add_urls()
        shows = [it.copy() for it in self.items if is_series(it['url'])]
        if not shows:
            messagebox.showinfo('No series / season', 'Add a series or season URL such as https://telequebec.tv/contenu/on-joue-avec-biscuit-et-cassonade')
            return
        self.stop_event.clear()
        self.scan_btn.config(state='disabled')
        self.start_btn.config(state='disabled')
        self.stop_btn.config(state='normal')
        self.worker = threading.Thread(target=self.discover_work, args=(shows, self.visible_var.get()), daemon=True)
        self.worker.start()

    def discover_work(self, shows, visible):
        for show in shows:
            if self.stop_event.is_set():
                break
            self.events.put(('item', show['id'], 'Scanning'))
            try:
                found = discover(show['url'], log=self.log, stop=self.stop_event.is_set, visible=visible)
                for ep in found:
                    self.events.put(('discovered', ep))
                self.events.put(('item', show['id'], f'Found {len(found)}'))
            except InterruptedError:
                self.events.put(('item', show['id'], 'Stopped'))
                break
            except Exception as exc:
                self.log(f'Series/season scan failed for {show["url"]}: {exc}')
                self.events.put(('item', show['id'], 'Scan failed'))
        self.events.put(('finished',))

    def import_txt(self):
        path = filedialog.askopenfilename(filetypes=[('Text files', '*.txt'), ('All files', '*.*')])
        if path:
            try:
                data = Path(path).read_text(encoding='utf-8-sig')
                self.url_text.insert(END, data + '\n')
                self.add_urls()
            except Exception as exc:
                messagebox.showerror('Import error', str(exc))

    def remove_selected(self):
        if self.worker and self.worker.is_alive():
            return
        selected = set(self.tree.selection())
        self.items = [it for it in self.items if it['id'] not in selected]
        for iid in selected:
            self.tree.delete(iid)

    def clear_queue(self):
        if self.worker and self.worker.is_alive():
            return
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.items.clear()

    def choose_dir(self):
        path = filedialog.askdirectory(initialdir=self.output_var.get())
        if path:
            self.output_var.set(path)

    def set_process(self, proc):
        self.current_proc = proc

    def start(self):
        self.add_urls()
        if self.worker and self.worker.is_alive():
            return
        if not any((item.get('selected') and item['status'] in ('Queued', 'Failed', 'Stopped')) or (item.get('kind') in ('Series', 'Season') and item['status'] != 'Scanning') for item in self.items):
            messagebox.showinfo('No URLs', 'Add a series, season, or episode URL.')
            return
        missing = [name for name, (state, _) in tools_manager.statuses().items() if state != 'Installed']
        if missing:
            messagebox.showerror('Missing dependencies', 'Install these from Tools & Dependencies:\n' + '\n'.join(missing))
            self.open_tools()
            return
        try:
            Path(self.output_var.get()).mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror('Output directory', str(exc))
            return
        self.stop_event.clear()
        self.start_btn.config(state='disabled')
        self.scan_btn.config(state='disabled')
        self.stop_btn.config(state='normal')
        opts = dict(output_root=Path(self.output_var.get()), visible=self.visible_var.get(),
                    subtitles=self.subs_var.get(), artwork=self.art_var.get(),
                    release_name=self.release_name_var.get().strip())
        self.worker = threading.Thread(target=self.work, args=(opts,), daemon=True)
        self.worker.start()

    def work(self, opts):
        # Automatically resolve series and season URLs before downloading.
        # A season URL is restricted by discover() to its requested season.
        pending = [item.copy() for item in self.items
                   if item.get('selected') and item['status'] in ('Queued', 'Failed', 'Stopped')]
        queued_urls = {item['url'] for item in pending}
        scan_targets = [item.copy() for item in self.items
                        if item.get('kind') in ('Series', 'Season')
                        and item['status'] != 'Scanning']
        for target in scan_targets:
            if self.stop_event.is_set():
                break
            self.events.put(('status', 'Scanning ' + target['kind'].lower()))
            self.events.put(('item', target['id'], 'Scanning'))
            try:
                episodes = discover(target['url'], log=self.log, stop=self.stop_event.is_set,
                                    visible=opts['visible'])
                new_count = 0
                for ep in episodes:
                    if ep['url'] in queued_urls:
                        continue
                    queued_urls.add(ep['url'])
                    new_count += 1
                    pending.append({'id': None, 'url': ep['url'], 'status': 'Queued',
                                    'selected': True, 'hints': ep, 'kind': 'Episode', 'organize': True})
                    self.events.put(('discovered', ep))
                self.events.put(('item', target['id'], f'Found {len(episodes)}'))
                self.log(f'{target["kind"]}: {len(episodes)} episodes found; {new_count} added to queue')
            except InterruptedError:
                self.events.put(('item', target['id'], 'Stopped'))
                break
            except Exception as exc:
                self.log(f'Scan failed for {target["url"]}: {exc}')
                self.events.put(('item', target['id'], 'Scan failed'))
        total = len(pending)
        self.events.put(('progress_max', total or 1))
        for i, item in enumerate(pending, 1):
            if self.stop_event.is_set():
                break
            self.events.put(('status', f'Processing {i}/{total}'))
            if item['id'] is not None:
                self.events.put(('item', item['id'], 'Working'))
            self.events.put(('item_by_url', item['url'], 'Working'))
            try:
                result, ep = download_episode(item['url'], log=self.log, is_stopped=self.stop_event.is_set,
                                              set_process=self.set_process, hints=item.get('hints'),
                                              organize=item.get('organize', False), **opts)
                self.log(f'{result}: {ep.show} — {ep.title}')
            except InterruptedError:
                result = 'Stopped'
            except Exception as exc:
                result = 'Failed'
                self.log(f'ERROR for {item["url"]}: {exc}')
            self.events.put(('item_by_url', item['url'], result))
            self.events.put(('progress', i))
        self.events.put(('finished',))

    def stop(self):
        self.stop_event.set()
        self.status_var.set('Stopping…')
        proc = self.current_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                typ = event[0]
                if typ == 'log':
                    self.log_box.config(state='normal')
                    self.log_box.insert(END, event[1] + '\n')
                    self.log_box.see(END)
                    self.log_box.config(state='disabled')
                elif typ == 'discovered':
                    data = event[1]
                    if not any(it['url'] == data['url'] for it in self.items):
                        iid = self.tree.insert('', END, values=('Yes', data['url'], 'Queued'))
                        self.items.append({'id': iid, 'url': data['url'], 'status': 'Queued',
                                           'selected': True, 'hints': data, 'kind': 'Episode', 'organize': True})
                elif typ == 'item_by_url':
                    _, url, status = event
                    for it in self.items:
                        if it['url'] == url:
                            it['status'] = status
                            if self.tree.exists(it['id']):
                                vals = self.tree.item(it['id'], 'values')
                                self.tree.item(it['id'], values=(vals[0], vals[1], status))
                elif typ == 'item':
                    _, iid, status = event
                    for it in self.items:
                        if it['id'] == iid:
                            it['status'] = status
                    if self.tree.exists(iid):
                        vals = self.tree.item(iid, 'values')
                        self.tree.item(iid, values=(vals[0], vals[1], status))
                elif typ == 'status':
                    self.status_var.set(event[1])
                elif typ == 'progress_max':
                    self.bar.config(maximum=event[1], value=0)
                elif typ == 'progress':
                    self.bar.config(value=event[1])
                elif typ == 'finished':
                    self.status_var.set('Stopped.' if self.stop_event.is_set() else 'Ready — scan completed / queue processed.')
                    self.start_btn.config(state='normal')
                    self.scan_btn.config(state='normal')
                    self.stop_btn.config(state='disabled')
        except queue.Empty:
            pass
        self.root.after(100, self.drain_events)

    def on_close(self):
        self.stop()
        self.root.destroy()


if __name__ == '__main__':
    root = Tk()
    try:
        ttk.Style(root).theme_use('vista')
    except Exception:
        pass
    TeleQuebecApp(root)
    root.mainloop()
