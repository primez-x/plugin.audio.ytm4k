# -*- coding: utf-8 -*-
"""
    YTM4K - Shared data models and normalization helpers.

    Pure standard-library Python; zero Kodi imports so every module and test
    runs cleanly on host Python as well as Kodi.

    SPDX-License-Identifier: GPL-2.0-only
"""

import re

VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
PLAYBACK_MODES = ('audio_only', 'video_when_available', 'always_video')
AUDIO_CODECS = ('opus', 'aac')


def valid_video_id(value):
    return isinstance(value, str) and bool(VIDEO_ID_RE.fullmatch(value.strip()))


def extract_video_id(text):
    """Extract an 11-character YouTube/YTM video ID from a URL or raw ID."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if valid_video_id(cleaned):
        return cleaned
    patterns = (
        r'(?:[?&]v=)([A-Za-z0-9_-]{11})',
        r'(?:youtu\.be/)([A-Za-z0-9_-]{11})',
        r'(?:/shorts/)([A-Za-z0-9_-]{11})',
        r'(?:/embed/)([A-Za-z0-9_-]{11})',
    )
    for pattern in patterns:
        match = re.search(pattern, cleaned)
        if match:
            return match.group(1)
    return None


def extract_playlist_id(text):
    """Extract a YouTube/YTM playlist ID from a URL or raw playlist ID."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    match = re.search(r'(?:[?&]list=)([A-Za-z0-9_-]{2,128})', cleaned)
    if match:
        return match.group(1)
    if re.fullmatch(r'(?:PL|OLAK5uy_|RD|UU|LL|LM|VL)[A-Za-z0-9_-]{2,128}', cleaned):
        return cleaned
    return None


def normalize_playback_mode(mode):
    if mode in PLAYBACK_MODES:
        return mode
    return 'audio_only'


def parse_duration_seconds(text):
    """Parse '3:45', '1:02:03', ISO-8601 'PT3M45S', or integer seconds."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return max(0, int(text))
    if not isinstance(text, str):
        return 0
    raw = text.strip()
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw)
    iso = re.fullmatch(r'P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', raw)
    if iso and any(iso.groups()):
        days, hours, mins, secs = (int(group or 0) for group in iso.groups())
        return ((days * 24 + hours) * 60 + mins) * 60 + secs
    parts = raw.split(':')
    if 2 <= len(parts) <= 3 and all(p.isdigit() for p in parts):
        total = 0
        for part in parts:
            total = total * 60 + int(part)
        return total
    return 0


def best_thumbnail(thumbnails):
    """Pick the largest usable thumbnail URL from an InnerTube/Data API list."""
    if isinstance(thumbnails, str):
        return thumbnails
    if isinstance(thumbnails, dict):
        thumbnails = list(thumbnails.values())
    if not isinstance(thumbnails, list):
        return ''
    valid = [t for t in thumbnails if isinstance(t, dict) and t.get('url')]
    if not valid:
        return ''
    valid.sort(key=lambda t: (int(t.get('width') or 0) * int(t.get('height') or 0)), reverse=True)
    url = valid[0]['url']
    if url.startswith('//'):
        return 'https:' + url
    return url


def normalize_track(raw):
    """Return a canonical track dict with predictable keys."""
    if not isinstance(raw, dict):
        return None
    vid = raw.get('video_id') or raw.get('id') or raw.get('videoId') or ''
    if not valid_video_id(str(vid)):
        return None
    artists_raw = raw.get('artists')
    artist = raw.get('artist') or ''
    artist_id = raw.get('artist_id') or ''
    if not artist and isinstance(artists_raw, list):
        names = []
        for entry in artists_raw:
            if isinstance(entry, dict) and entry.get('name'):
                names.append(str(entry['name']).strip())
                if not artist_id and entry.get('id'):
                    artist_id = str(entry['id']).strip()
            elif isinstance(entry, str) and entry.strip():
                names.append(entry.strip())
        artist = ', '.join(names)
    album_raw = raw.get('album')
    album = ''
    album_id = raw.get('album_id') or ''
    if isinstance(album_raw, dict):
        album = str(album_raw.get('name') or '').strip()
        album_id = album_id or str(album_raw.get('id') or '').strip()
    elif isinstance(album_raw, str):
        album = album_raw.strip()
    thumb = raw.get('thumbnail') or best_thumbnail(raw.get('thumbnails'))
    if not thumb:
        thumb = 'https://i.ytimg.com/vi/%s/hqdefault.jpg' % vid
    return {
        'type': 'track',
        'id': str(vid).strip(),
        'video_id': str(vid).strip(),
        'title': str(raw.get('title') or 'Unknown Track').strip(),
        'artist': str(artist or 'Unknown Artist').strip(),
        'artist_id': str(artist_id or '').strip(),
        'album': album,
        'album_id': str(album_id or '').strip(),
        'duration': parse_duration_seconds(raw.get('duration') or raw.get('duration_seconds') or 0),
        'year': int(raw.get('year') or 0) if str(raw.get('year') or '').isdigit() else 0,
        'track_number': int(raw.get('track_number') or 0) if str(raw.get('track_number') or '').isdigit() else 0,
        'thumbnail': thumb,
        'fanart': str(raw.get('fanart') or thumb).strip(),
        'is_video': bool(raw.get('is_video', False)),
        'video_counterpart_id': str(raw.get('video_counterpart_id') or '').strip(),
        'set_video_id': str(raw.get('set_video_id') or '').strip(),
    }


def normalize_collection(raw, kind):
    """Return a canonical album, artist, or playlist dict."""
    if not isinstance(raw, dict):
        return None
    item_id = str(raw.get('id') or raw.get('browseId') or raw.get('playlistId') or '').strip()
    if not item_id:
        return None
    thumb = raw.get('thumbnail') or best_thumbnail(raw.get('thumbnails'))
    return {
        'type': kind,
        'id': item_id,
        'title': str(raw.get('title') or raw.get('name') or item_id).strip(),
        'subtitle': str(raw.get('subtitle') or raw.get('artist') or raw.get('author') or '').strip(),
        'year': int(raw.get('year') or 0) if str(raw.get('year') or '').isdigit() else 0,
        'track_count': int(raw.get('track_count') or 0) if str(raw.get('track_count') or '').isdigit() else 0,
        'thumbnail': thumb,
        'fanart': str(raw.get('fanart') or thumb).strip(),
        'playlist_id': str(raw.get('playlist_id') or '').strip(),
        'params': str(raw.get('params') or '').strip(),
    }
