# -*- coding: utf-8 -*-
"""
    YTM4K - Synced and plain lyrics from LRCLIB (https://lrclib.net).

    Pure standard-library Python; zero Kodi imports. The HTTP transport is
    injectable so tests run offline: opener(url, headers, timeout) -> bytes.

    SPDX-License-Identifier: GPL-2.0-only
"""

import io
import json
import re
import unicodedata
import urllib.error
import urllib.parse

import http_pool


GET_URL = 'https://lrclib.net/api/get'
SEARCH_URL = 'https://lrclib.net/api/search'
USER_AGENT = 'YTM4K-Kodi/0.1.0'
TIMEOUT = 10
# A track without lyrics is checked again after one day.
MISS_TTL = 86400
# Search results may differ from the track duration by this many seconds.
DURATION_TOLERANCE = 5

_TIMESTAMP_RE = re.compile(r'\[(\d+):(\d{1,2}(?:[.:]\d{1,3})?)\]')
_WORD_TIMESTAMP_RE = re.compile(r'<\d+:\d{1,2}(?:[.:]\d{1,3})?>')
_OFFSET_RE = re.compile(r'^\s*\[offset:\s*([+-]?\d+)\s*\]', re.IGNORECASE | re.MULTILINE)
_EXTRA_RE = re.compile(r'\s*[\(\[][^\)\]]*[\)\]]')
_FEAT_RE = re.compile(r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$', re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r'\s*(?:,|&|\bfeat\.?|\bft\.?)\s*', re.IGNORECASE)


def _default_opener(url, headers, timeout):
    status, resp_headers, raw = http_pool.request(
        'GET', url, headers=headers, timeout=timeout, accept_gzip=True,
    )
    if status >= 400:
        raise urllib.error.HTTPError(url, status, 'HTTP %d' % status, resp_headers, io.BytesIO(raw))
    return raw


def _result(synced, plain, source):
    return {'synced': synced or '', 'plain': plain or '', 'source': source}


def _words(text):
    text = unicodedata.normalize('NFKD', str(text or '').casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(
        char for char in text if not unicodedata.combining(char))))


def cache_key(title, artist, duration=0):
    return 'lrclib:%s|%s|%d' % (_words(artist), _words(title), int(duration or 0))


def _request(opener, url, params):
    """Return decoded JSON, or None when LRCLIB has no match (HTTP 400/404)."""
    try:
        raw = opener(url + '?' + urllib.parse.urlencode(params),
                     {'User-Agent': USER_AGENT, 'Accept': 'application/json'}, TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return None
        raise
    return json.loads(raw)


def _lyrics(record):
    return str(record.get('syncedLyrics') or ''), str(record.get('plainLyrics') or '')


def _has_lyrics(record):
    return isinstance(record, dict) and bool(record.get('syncedLyrics') or record.get('plainLyrics'))


def _best_match(results, title, duration):
    """Prefer synced lyrics with the closest duration; reject other songs."""
    wanted = _words(title)
    candidates = []
    for record in results if isinstance(results, list) else []:
        if not _has_lyrics(record) or record.get('instrumental'):
            continue
        name = _words(record.get('trackName'))
        padded_name, padded_wanted = ' %s ' % name, ' %s ' % wanted
        if not wanted or not name or (padded_wanted not in padded_name
                                      and padded_name not in padded_wanted):
            continue
        try:
            delta = abs(float(record.get('duration') or 0) - duration) if duration > 0 else 0
        except (TypeError, ValueError):
            continue
        if delta > DURATION_TOLERANCE:
            continue
        candidates.append((0 if record.get('syncedLyrics') else 1, delta, len(candidates), record))
    return min(candidates)[3] if candidates else None


def _variants(title, artist):
    variants = [(title, artist)]
    clean_title = _FEAT_RE.sub('', _EXTRA_RE.sub('', title)).strip() or title
    clean_artist = _ARTIST_SPLIT_RE.split(artist, maxsplit=1)[0].strip() or artist
    if (clean_title, clean_artist) != (title, artist):
        variants.append((clean_title, clean_artist))
    return variants


def _lookup(opener, title, artist, album, duration):
    params = {'track_name': title, 'artist_name': artist}
    if album:
        params['album_name'] = album
    if duration > 0:
        params['duration'] = duration
    record = _request(opener, GET_URL, params)
    if isinstance(record, dict) and record.get('instrumental'):
        return '', ''
    if _has_lyrics(record):
        return _lyrics(record)
    for query_title, query_artist in _variants(title, artist):
        best = _best_match(_request(opener, SEARCH_URL, {
            'track_name': query_title, 'artist_name': query_artist}), query_title, duration)
        if best is not None:
            return _lyrics(best)
    return '', ''


def fetch_lyrics(title, artist, album='', duration=0, store=None, opener=None):
    """Return {'synced', 'plain', 'source'} with source 'lrclib', 'cache' or 'none'."""
    title = str(title or '').strip()
    artist = str(artist or '').strip()
    album = str(album or '').strip()
    duration = int(duration or 0)
    if not title:
        return _result('', '', 'none')
    key = cache_key(title, artist, duration)
    if store is not None:
        cached = store.get_lyrics(key)
        if cached is not None:
            if cached['synced'] or cached['plain']:
                return _result(cached['synced'], cached['plain'], 'cache')
            if store.get_lyrics(key, ttl=MISS_TTL) is not None:
                return _result('', '', 'none')
    try:
        synced, plain = _lookup(opener or _default_opener, title, artist, album, duration)
    except (OSError, ValueError):
        # Network or decode failure: do not cache, try again next time.
        return _result('', '', 'none')
    if store is not None:
        store.set_lyrics(key, synced, plain)
    return _result(synced, plain, 'lrclib' if synced or plain else 'none')


def parse_lrc(lrc_text):
    """Return sorted (seconds, text) pairs from LRC text; metadata tags are skipped."""
    if not isinstance(lrc_text, str):
        return []
    offset_match = _OFFSET_RE.search(lrc_text)
    # A positive [offset:] in milliseconds shows the lyrics earlier.
    offset = int(offset_match.group(1)) / 1000.0 if offset_match else 0.0
    lines = []
    for raw in lrc_text.splitlines():
        stamps = []
        position = 0
        stripped = raw.strip()
        match = _TIMESTAMP_RE.match(stripped)
        while match:
            stamps.append(int(match.group(1)) * 60 + float(match.group(2).replace(':', '.')))
            position = match.end()
            match = _TIMESTAMP_RE.match(stripped, position)
        if not stamps:
            continue
        text = _WORD_TIMESTAMP_RE.sub('', stripped[position:]).strip()
        for stamp in stamps:
            lines.append((max(0.0, round(stamp - offset, 3)), text))
    lines.sort(key=lambda line: line[0])
    return lines
