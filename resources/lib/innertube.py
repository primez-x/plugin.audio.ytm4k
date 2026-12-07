# -*- coding: utf-8 -*-
"""
    YTM4K - YouTube Music InnerTube client.

    - Catalog: the signed-out WEB_REMIX client. Google rejects OAuth bearer
      tokens on WEB_REMIX since August 2025 (ytmusicapi#813).
    - Account: the TVHTML5 client with the Google TV OAuth token, plus the
      YouTube Data API v3 through oauth.OAuthManager.
    - Playback: the signed-out no-PO-token player clients that SmartTube uses;
      they return direct stream URLs.

    Pure standard-library Python; zero Kodi imports. HTTP transports are
    injectable so tests run offline:

    - opener(url, data, headers, timeout) -> bytes for POST requests.
    - get_opener(url, headers, timeout) -> bytes for GET requests.

    SPDX-License-Identifier: GPL-2.0-only
"""

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import re
import time
import unicodedata
import urllib.error
import urllib.parse

import http_pool
import models
from oauth import OAuthError


MUSIC_URL = 'https://music.youtube.com/youtubei/v1/{endpoint}?key={key}&prettyPrint=false'
TV_URL = 'https://www.youtube.com/youtubei/v1/{endpoint}?alt=json'
PLAYER_URL = 'https://www.youtube.com/youtubei/v1/{endpoint}?key={key}&prettyPrint=false'
TIMEOUT = 15
MAX_PAGES = 50
# Tab content requests of one tabbed TV library page (the pages of each tab are not counted).
MAX_TV_TABS = 8
_WORKERS = 8

# Public InnerTube client keys (shipped in YouTube's own clients; these are
# not user credentials). Client versions need periodic bumps, as upstream.
WEB_REMIX_KEY = 'AIzaSyC9XL3ZjWddXya6X74dJoCTL-WEYFDNX30'
_ANDROID_KEY = 'AIzaSyA8eiZmM1FaDVjRy-df2KTyQ_vz_yYM39w'
_IOS_KEY = 'AIzaSyB-63vPrdThhKuerbB2N_l7Kwwcxj6yUAc'
_TESTSUITE_PARAMS = '2AMB'
WEB_USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36')
TV_USER_AGENT = 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version'
TV_PLAYER_USER_AGENT = (
    'Mozilla/5.0 (SMART-TV; Linux; Tizen 5.0) AppleWebKit/538.1 '
    '(KHTML, like Gecko) Version/5.0 TV Safari/538.1'
)
TV_PLAYER_CLIENT_VERSION = '7.20261202.16.00'
PREMIUM_PROBE_VIDEO_ID = 'khnokW3Mw24'

CLIENTS = {
    'web_remix': {
        'url': MUSIC_URL,
        'key': WEB_REMIX_KEY,
        'client': {'clientName': 'WEB_REMIX', 'clientVersion': '1.20260401.01.00'},
        'headers': {
            'User-Agent': WEB_USER_AGENT,
            'X-YouTube-Client-Name': '67',
            'X-YouTube-Client-Version': '1.20260401.01.00',
            'Origin': 'https://music.youtube.com',
            'Referer': 'https://music.youtube.com/',
        },
    },
    'tvhtml5': {
        'url': TV_URL,
        'client': {'clientName': 'TVHTML5', 'clientVersion': '7.20250923.13.00'},
        'headers': {
            'User-Agent': TV_USER_AGENT,
            'X-YouTube-Client-Name': '7',
            'X-YouTube-Client-Version': '7.20250923.13.00',
        },
    },
    'android_testsuite': {
        'url': PLAYER_URL,
        'key': _ANDROID_KEY,
        'client': {
            'clientName': 'ANDROID',
            'clientVersion': '20.10.38',
            'androidSdkVersion': 32,
            'osName': 'Android',
            'osVersion': '15',
            'platform': 'MOBILE',
        },
        'params': _TESTSUITE_PARAMS,
        'headers': {
            'User-Agent': 'com.google.android.youtube/20.10.38 (Linux; U; Android 15) gzip',
            'X-YouTube-Client-Name': '3',
            'X-YouTube-Client-Version': '20.10.38',
        },
    },
    'ios_testsuite': {
        'url': PLAYER_URL,
        'key': _IOS_KEY,
        'client': {
            'clientName': 'IOS',
            'clientVersion': '20.20.7',
            'deviceMake': 'Apple',
            'deviceModel': 'iPhone16,2',
            'osName': 'iOS',
            'osVersion': '18.5.0.22F76',
            'platform': 'MOBILE',
        },
        'params': _TESTSUITE_PARAMS,
        'headers': {
            'User-Agent': ('com.google.ios.youtube/20.20.7 '
                           '(iPhone16,2; U; CPU iOS 18_5_0 like Mac OS X)'),
            'X-YouTube-Client-Name': '5',
            'X-YouTube-Client-Version': '20.20.7',
        },
    },
    'android_vr': {
        'url': PLAYER_URL,
        'key': _ANDROID_KEY,
        'client': {
            'clientName': 'ANDROID_VR',
            'clientVersion': '1.65.10',
            'androidSdkVersion': 34,
            'deviceMake': 'Oculus',
            'deviceModel': 'Quest 3',
            'osName': 'Android',
            'osVersion': '14',
        },
        'headers': {
            'User-Agent': ('com.google.android.apps.youtube.vr.oculus/1.65.10 '
                           '(Linux; U; Android 14; eureka-user '
                           'Build/UP1A.231005.007.A1) gzip'),
            'X-YouTube-Client-Name': '28',
            'X-YouTube-Client-Version': '1.65.10',
        },
    },
}

# First playable answer wins; android_vr 1.65.10 is 403-blocked by YouTube since 2026-08.
PLAYER_CLIENT_ORDER = ('android_testsuite', 'ios_testsuite')

# WEB_REMIX search filter params (same values as ytmusicapi).
SEARCH_PARAMS = {
    'songs': 'EgWKAQIIAWoMEA4QChADEAQQCRAF',
    'videos': 'EgWKAQIQAWoMEA4QChADEAQQCRAF',
    'albums': 'EgWKAQIYAWoMEA4QChADEAQQCRAF',
    'artists': 'EgWKAQIgAWoMEA4QChADEAQQCRAF',
    'playlists': 'EgeKAQQoAEABagwQDhAKEAMQBBAJEAU%3D',
}
_SEARCH_KEYS = {'songs': 'tracks', 'videos': 'videos', 'albums': 'albums',
                'artists': 'artists', 'playlists': 'playlists'}

RATING_ENDPOINTS = {'LIKE': 'like/like', 'INDIFFERENT': 'like/removelike', 'DISLIKE': 'like/dislike'}
PREFERRED_AUDIO_ITAGS = {'opus': (774, 251), 'aac': (141, 140)}
PREMIUM_AUDIO_ITAGS = frozenset((774, 141))

_VIDEO_TYPES = ('MUSIC_VIDEO_TYPE_OMV', 'MUSIC_VIDEO_TYPE_UGC', 'MUSIC_VIDEO_TYPE_OFFICIAL_SOURCE_MUSIC')
_PAGE_KINDS = {
    'MUSIC_PAGE_TYPE_ALBUM': 'album',
    'MUSIC_PAGE_TYPE_ARTIST': 'artist',
    'MUSIC_PAGE_TYPE_PLAYLIST': 'playlist',
    'MUSIC_PAGE_TYPE_USER_CHANNEL': 'channel',
}
_TILE_KINDS = {
    'TILE_CONTENT_TYPE_VIDEO': 'track',
    'TILE_CONTENT_TYPE_PLAYLIST': 'playlist',
    'TILE_CONTENT_TYPE_CHANNEL': 'artist',
}
# English type labels that lead WEB_REMIX subtitles, for example "Song" or "Album".
_LABELS = frozenset(('song', 'video', 'album', 'single', 'ep', 'artist', 'playlist',
                     'episode', 'podcast', 'profile', 'station', 'audiobook'))

_ITEM_KEYS = frozenset(('musicResponsiveListItemRenderer', 'musicTwoRowItemRenderer',
                        'playlistPanelVideoWrapperRenderer', 'playlistPanelVideoRenderer', 'tileRenderer'))
_HEADER_KEYS = frozenset(('musicResponsiveHeaderRenderer', 'musicDetailHeaderRenderer',
                          'musicImmersiveHeaderRenderer', 'musicVisualHeaderRenderer'))
_SEARCH_SHELVES = frozenset(('musicShelfRenderer', 'musicShelfContinuation',
                             'musicCardShelfRenderer', 'itemSectionRenderer'))
# Playlist suggestions load through the section list continuation, which is never followed.
_PLAYLIST_SHELVES = frozenset(('musicPlaylistShelfRenderer', 'musicPlaylistShelfContinuation',
                               'musicShelfRenderer', 'musicShelfContinuation'))
_ALBUM_SHELVES = frozenset(('musicShelfRenderer',))
_RADIO_SHELVES = frozenset(('playlistPanelRenderer', 'playlistPanelContinuation'))
_CONT_KEYS = frozenset(('nextContinuationData', 'nextRadioContinuationData', 'continuationCommand'))
_CARD_SHELF_KEYS = frozenset(('musicCardShelfRenderer',))
_CAROUSEL_KEYS = frozenset(('musicCarouselShelfRenderer',))
_NAV_BTN_KEYS = frozenset(('musicNavigationButtonRenderer',))
_ACTIVE_ACCT_KEYS = frozenset(('activeAccountHeaderRenderer',))
_ACCT_ITEM_KEYS = frozenset(('accountItemRenderer',))
_PREMIUM_NODE_KEYS = frozenset(('compactLinkRenderer', 'menuNavigationItemRenderer',
                                'menuServiceItemRenderer', 'metadataBadgeRenderer', 'badgeRenderer'))
_MATCH_SENTINEL = object()

_DURATION_RE = re.compile(r'^\d{1,3}(?::\d{2}){1,2}$')
_YEAR_RE = re.compile(r'^(?:19|20)\d{2}$')
_COUNT_RE = re.compile(r'^\d[\d.,\s]*[KMB]?\s', re.IGNORECASE)
_SQUARE_ART_RE = re.compile(r'=w(\d+)-h\1(?=\D|$)')
_ALBUM_PLAYLIST_RE = re.compile(r'OLAK5uy_[A-Za-z0-9_-]+')
_CHANNEL_ID_RE = re.compile(r'UC[A-Za-z0-9_-]{22}')
_KEY_RE = re.compile(r'^[A-Za-z][A-Za-z0-9]*$')
_SONGS_CHART_RE = re.compile(r'\bsongs?\b', re.IGNORECASE)
_VIDEOS_CHART_RE = re.compile(r'\bvideos?\b', re.IGNORECASE)
_TRENDING_CHART_RE = re.compile(r'\btrending\b', re.IGNORECASE)
_EXTRA_RE = re.compile(r'\s*[\(\[][^\)\]]*[\)\]]')
_FEAT_RE = re.compile(r'\s+(?:feat\.?|ft\.?|featuring)\s+.*$', re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r'\s*(?:,|&|\bfeat\.?|\bft\.?)\s*', re.IGNORECASE)
# Versions that are not the official music video, unless the track title says so.
_VIDEO_PENALTIES = ('live', 'cover', 'karaoke', 'lyric', 'lyrics', 'remix', 'instrumental',
                    'reaction', 'acoustic', 'audio', 'visualizer', 'nightcore', 'slowed',
                    'sped up', '8d', 'tutorial', 'concert', 'teaser', 'trailer')
_MIN_VIDEO_SCORE = 60
# Artist page carousels with releases of other artists.
_OTHER_RELEASES = ('appears on', 'featured on')


class InnertubeError(Exception):
    pass


def _default_opener(url, data, headers, timeout, idempotent=True):
    req_headers = dict(headers)
    req_headers.setdefault('Accept-Encoding', 'gzip')
    ua = req_headers.get('User-Agent') or ''
    if ua == TV_USER_AGENT:
        # Google Front End compresses TVHTML5 browse JSON (3.8 MB -> ~100 KB) when UA advertises gzip.
        req_headers['User-Agent'] = ua + ' (gzip)'
    status, resp_headers, raw = http_pool.request(
        'POST', url, body=data, headers=req_headers,
        timeout=timeout, accept_gzip=True, idempotent=idempotent,
    )
    if status >= 400:
        raise urllib.error.HTTPError(url, status, 'HTTP %d' % status, resp_headers, io.BytesIO(raw))
    return raw


# --- Untrusted JSON helpers ---

def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _str(value):
    return value if isinstance(value, str) else ''


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _finite_float(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _extract_loudness(data, fmt):
    """Return (track_lufs, loudness_db) from YouTube player audioConfig and format metadata."""
    audio_cfg = _dict(_get(data, 'playerConfig', 'audioConfig'))
    ac_loudness_db = _finite_float(audio_cfg.get('loudnessDb'))
    fmt_loudness_db = _finite_float(fmt.get('loudnessDb')) if isinstance(fmt, dict) else None
    loudness_db = fmt_loudness_db if fmt_loudness_db is not None else ac_loudness_db
    if loudness_db is not None and not (-40.0 <= loudness_db <= 40.0):
        loudness_db = None

    target_lkfs = _finite_float(audio_cfg.get('loudnessTargetLkfs'))
    if target_lkfs is None or not (-40.0 <= target_lkfs <= 0.0):
        target_lkfs = -14.0

    abs_lkfs = _finite_float(audio_cfg.get('trackAbsoluteLoudnessLkfs'))
    if abs_lkfs is None:
        abs_lkfs = _finite_float(audio_cfg.get('perceptualLoudnessDb'))

    track_lufs = None
    if abs_lkfs is not None and -60.0 <= abs_lkfs <= 10.0:
        track_lufs = abs_lkfs
        if (
            fmt_loudness_db is not None
            and ac_loudness_db is not None
            and -40.0 <= fmt_loudness_db <= 40.0
            and -40.0 <= ac_loudness_db <= 40.0
        ):
            track_lufs += (fmt_loudness_db - ac_loudness_db)
    elif loudness_db is not None:
        track_lufs = target_lkfs + loudness_db

    if track_lufs is not None:
        if not (-60.0 <= track_lufs <= 10.0):
            track_lufs = None
        else:
            track_lufs = round(track_lufs, 2)
    if loudness_db is not None:
        loudness_db = round(loudness_db, 2)
    return track_lufs, loudness_db


def _seconds(value):
    """Whole seconds from a digit string or an int; Kodi takes a duration as a C int."""
    if isinstance(value, str):
        value = int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else 0
    return _int(value) if _int(value) < 2 ** 31 else 0


def _get(obj, *path):
    for step in path:
        if isinstance(step, int):
            if not isinstance(obj, list) or not -len(obj) <= step < len(obj):
                return None
            obj = obj[step]
        elif isinstance(obj, dict):
            obj = obj.get(step)
        else:
            return None
    return obj


def _find(obj, keys):
    """Yield (key, dict) under any of keys in document order; matches are not searched."""
    key_set = keys if isinstance(keys, frozenset) else frozenset(keys)
    stack = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in reversed(node.items()):
                if key in key_set and isinstance(value, dict):
                    stack.append((_MATCH_SENTINEL, key, value))
                elif isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            for entry in reversed(node):
                if isinstance(entry, (dict, list)):
                    stack.append(entry)
        elif isinstance(node, tuple) and len(node) == 3 and node[0] is _MATCH_SENTINEL:
            yield node[1], node[2]


def _first(obj, key):
    """Return the first non-empty dict or list stored under key, else None."""
    stack = [obj]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            value = node.get(key)
            if isinstance(value, (dict, list)) and value:
                return value
            for child in reversed(node.values()):
                if isinstance(child, (dict, list)):
                    stack.append(child)
        elif isinstance(node, list):
            for entry in reversed(node):
                if isinstance(entry, (dict, list)):
                    stack.append(entry)
    return None


def _find_album_playlist_id(data):
    """Locate an album OLAK5uy_* playlist ID directly in parsed JSON without re-serializing."""
    direct = _play_playlist_id(data)
    if direct.startswith('OLAK5uy_'):
        return direct
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for val in reversed(node.values()):
                if isinstance(val, str):
                    if 'OLAK5uy_' in val:
                        match = _ALBUM_PLAYLIST_RE.search(val)
                        if match:
                            return match.group(0)
                elif isinstance(val, (dict, list)):
                    stack.append(val)
        elif isinstance(node, list):
            for entry in reversed(node):
                if isinstance(entry, str):
                    if 'OLAK5uy_' in entry:
                        match = _ALBUM_PLAYLIST_RE.search(entry)
                        if match:
                            return match.group(0)
                elif isinstance(entry, (dict, list)):
                    stack.append(entry)
    return ''


def _runs(node):
    node = _dict(node)
    runs = [run for run in _list(node.get('runs')) if isinstance(run, dict)]
    if not runs and _str(node.get('simpleText')):
        runs = [{'text': node['simpleText']}]
    return runs


def _text(node):
    return ''.join(_str(run.get('text')) for run in _runs(node)).strip()


def _browse_info(navigation):
    endpoint = _dict(_get(navigation, 'browseEndpoint'))
    page_type = _get(endpoint, 'browseEndpointContextSupportedConfigs',
                     'browseEndpointContextMusicConfig', 'pageType')
    return _str(endpoint.get('browseId')), _str(page_type), _str(endpoint.get('params'))


def _watch_info(navigation):
    endpoint = _dict(_get(navigation, 'watchEndpoint'))
    video_type = _get(endpoint, 'watchEndpointMusicSupportedConfigs',
                      'watchEndpointMusicConfig', 'musicVideoType')
    return _str(endpoint.get('videoId')), _str(endpoint.get('playlistId')), _str(video_type)


def _browse_kind(browse_id, page_type):
    if page_type:
        return _PAGE_KINDS.get(page_type, '')
    if browse_id.startswith('MPRE'):
        return 'album'
    if browse_id.startswith('UC'):
        return 'artist'
    if browse_id.startswith('VL'):
        return 'playlist'
    return ''


def _strip_vl(browse_id):
    return browse_id[2:] if browse_id.startswith('VL') else browse_id


def _count(text):
    match = re.match(r'\s*(\d[\d,.\s]*)', text or '')
    digits = re.sub(r'\D', '', match.group(1)) if match else ''
    return int(digits) if digits and len(digits) <= 9 else 0


def _art(thumbnails):
    """Largest thumbnail; square googleusercontent art is upscaled for 4K skins."""
    url = models.best_thumbnail(thumbnails)
    if 'googleusercontent.com' in url or 'ggpht.com' in url:
        url = _SQUARE_ART_RE.sub('=w1200-h1200', url, count=1)
    return url


def _thumbs(*nodes):
    for node in nodes:
        found = _first(node, 'thumbnails')
        if isinstance(found, list):
            return found
    return []


def _parse_runs(runs):
    """Split subtitle runs into artists, album, year, duration, type label and texts."""
    info = {'artists': [], 'album': None, 'year': 0, 'duration': 0, 'label': '', 'texts': []}
    segments = [[]]
    for run in runs:
        if _str(run.get('text')).strip() == '\u2022':
            segments.append([])
        else:
            segments[-1].append(run)
    for index, segment in enumerate(segments):
        text = ''.join(_str(run.get('text')) for run in segment).strip()
        if not text:
            continue
        linked = False
        for run in segment:
            browse_id, page_type, _ = _browse_info(run.get('navigationEndpoint'))
            kind = _browse_kind(browse_id, page_type)
            name = _str(run.get('text')).strip()
            if kind in ('artist', 'channel') and name:
                info['artists'].append({'name': name, 'id': browse_id})
                linked = True
            elif kind == 'album' and name:
                info['album'] = {'name': name, 'id': browse_id}
                linked = True
        if linked:
            continue
        if index == 0 and text.casefold() in _LABELS:
            info['label'] = text.casefold()
        elif _DURATION_RE.match(text):
            info['duration'] = models.parse_duration_seconds(text)
        elif _YEAR_RE.match(text):
            info['year'] = int(text)
        else:
            info['texts'].append(text)
    return info


def _raw(kind, title, info, thumbnails, video_id='', browse_id='', params='',
         video_type='', track_number=0, set_video_id='', playlist_id=''):
    """Intermediate item shared by every renderer parser."""
    if kind == 'playlist':
        browse_id = _strip_vl(browse_id)
        playlist_id = playlist_id or browse_id
    return {
        'kind': kind,
        'id': video_id if kind == 'track' else browse_id,
        'video_id': video_id,
        'browse_id': browse_id,
        'params': params,
        'music_video_type': video_type,
        'title': title,
        'artists': info['artists'],
        'album': info['album'],
        'year': info['year'],
        'duration': info['duration'],
        'label': info['label'],
        'texts': info['texts'],
        'thumbnail': _art(thumbnails),
        'track_number': track_number,
        'set_video_id': set_video_id,
        'playlist_id': playlist_id,
        'video_counterpart_id': '',
    }


def _kind(item_browse, video_id, video_type, title_browse):
    if item_browse[0]:
        return _browse_kind(item_browse[0], item_browse[1])
    if video_id:
        return '' if video_type == 'MUSIC_VIDEO_TYPE_PODCAST_EPISODE' else 'track'
    return _browse_kind(title_browse[0], title_browse[1])


def _play_playlist_id(*nodes):
    for node in nodes:
        endpoint = _first(node, 'watchPlaylistEndpoint')
        if isinstance(endpoint, dict) and _str(endpoint.get('playlistId')):
            return endpoint['playlistId']
    return ''


def _responsive(renderer):
    columns = [_get(column, 'musicResponsiveListItemFlexColumnRenderer', 'text')
               for column in _list(renderer.get('flexColumns'))]
    title_runs = _runs(columns[0]) if columns else []
    subtitle_runs = []
    for column in columns[1:]:
        runs = _runs(column)
        if runs and subtitle_runs:
            subtitle_runs.append({'text': ' \u2022 '})
        subtitle_runs.extend(runs)
    info = _parse_runs(subtitle_runs)
    for column in _list(renderer.get('fixedColumns')):
        text = _text(_get(column, 'musicResponsiveListItemFixedColumnRenderer', 'text'))
        if _DURATION_RE.match(text):
            info['duration'] = models.parse_duration_seconds(text)
    title_nav = _get(title_runs, 0, 'navigationEndpoint')
    video_id, _, video_type = _watch_info(title_nav)
    overlay = _get(renderer, 'overlay', 'musicItemThumbnailOverlayRenderer', 'content',
                   'musicPlayButtonRenderer', 'playNavigationEndpoint')
    overlay_id, _, overlay_type = _watch_info(overlay)
    video_id = _str(_get(renderer, 'playlistItemData', 'videoId')) or video_id or overlay_id
    video_type = video_type or overlay_type
    item_browse = _browse_info(renderer.get('navigationEndpoint'))
    title_browse = _browse_info(title_nav)
    kind = _kind(item_browse, video_id, video_type, title_browse)
    browse_id, _, params = item_browse if item_browse[0] else title_browse
    index = _text(renderer.get('index'))
    return _raw(kind, ''.join(_str(run.get('text')) for run in title_runs).strip(), info,
                _thumbs(renderer.get('thumbnail')), video_id=video_id, browse_id=browse_id,
                params=params, video_type=video_type,
                track_number=int(index) if index.isdigit() else 0,
                set_video_id=_str(_get(renderer, 'playlistItemData', 'playlistSetVideoId')),
                playlist_id=_play_playlist_id(renderer.get('overlay')))


def _two_row(renderer):
    navigation = renderer.get('navigationEndpoint')
    item_browse = _browse_info(navigation)
    video_id, _, video_type = _watch_info(navigation)
    title_runs = _runs(renderer.get('title'))
    title_browse = _browse_info(_get(title_runs, 0, 'navigationEndpoint'))
    kind = _kind(item_browse, video_id, video_type, title_browse)
    browse_id, _, params = item_browse if item_browse[0] else title_browse
    return _raw(kind, _text(renderer.get('title')), _parse_runs(_runs(renderer.get('subtitle'))),
                _thumbs(renderer.get('thumbnailRenderer')), video_id=video_id,
                browse_id=browse_id, params=params, video_type=video_type,
                playlist_id=_play_playlist_id(renderer.get('thumbnailOverlay')))


def _panel(renderer):
    renderer = _dict(renderer)
    video_id, _, video_type = _watch_info(renderer.get('navigationEndpoint'))
    video_id = _str(renderer.get('videoId')) or video_id
    if not video_id:
        return None
    info = _parse_runs(_runs(renderer.get('longBylineText')))
    length = _text(renderer.get('lengthText'))
    if _DURATION_RE.match(length):
        info['duration'] = models.parse_duration_seconds(length)
    return _raw('track', _text(renderer.get('title')), info, _thumbs(renderer.get('thumbnail')),
                video_id=video_id, video_type=video_type)


def _panel_wrapper(renderer):
    """An ATV song with its OMV music video counterpart, or the reverse."""
    item = _panel(_get(renderer, 'primaryRenderer', 'playlistPanelVideoRenderer'))
    counterpart = _get(renderer, 'counterpart', 0, 'counterpartRenderer', 'playlistPanelVideoRenderer')
    other = _panel(counterpart) if counterpart else None
    if item and other and other['video_id'] != item['video_id']:
        item['video_counterpart_id'] = other['video_id']
    return item


def _tile(renderer):
    """TVHTML5 tile (library pages of the TV client)."""
    command = renderer.get('onSelectCommand')
    video_id, _, video_type = _watch_info(command)
    browse_id, page_type, params = _browse_info(command)
    content_id = _str(renderer.get('contentId'))
    # TV tiles have only VIDEO, PLAYLIST and CHANNEL types: a saved album is a PLAYLIST tile that opens an album page.
    kind = _kind((browse_id, page_type, params), video_id, video_type, ('', '', '')) or _TILE_KINDS.get(
        _str(renderer.get('contentType')))
    metadata = _dict(_get(renderer, 'metadata', 'tileMetadataRenderer'))
    runs = []
    for line in _list(metadata.get('lines')):
        for entry in _list(_get(line, 'lineRenderer', 'items')):
            text = _text(_get(entry, 'lineItemRenderer', 'text'))
            if text and text != '\u2022':
                if runs:
                    runs.append({'text': ' \u2022 '})
                runs.append({'text': text})
    info = _parse_runs(runs)
    header = _dict(_get(renderer, 'header', 'tileHeaderRenderer'))
    for overlay in _list(header.get('thumbnailOverlays')):
        length = _text(_get(overlay, 'thumbnailOverlayTimeStatusRenderer', 'text'))
        if _DURATION_RE.match(length):
            info['duration'] = models.parse_duration_seconds(length)
    if kind == 'track':
        video_id = video_id or content_id
    else:
        browse_id = browse_id or content_id
    return _raw(kind, _text(metadata.get('title')), info, _thumbs(header.get('thumbnail')),
                video_id=video_id, browse_id=browse_id, params=params, video_type=video_type)


def _card(renderer):
    """Top result card of an unfiltered search."""
    title_runs = _runs(renderer.get('title'))
    navigation = _get(title_runs, 0, 'navigationEndpoint') or renderer.get('onTap')
    video_id, _, video_type = _watch_info(navigation)
    browse = _browse_info(navigation)
    kind = _kind(browse, video_id, video_type, ('', '', ''))
    return _raw(kind, _text(renderer.get('title')), _parse_runs(_runs(renderer.get('subtitle'))),
                _thumbs(renderer.get('thumbnail')), video_id=video_id, browse_id=browse[0],
                params=browse[2], video_type=video_type)


_PARSERS = {
    'musicResponsiveListItemRenderer': _responsive,
    'musicTwoRowItemRenderer': _two_row,
    'playlistPanelVideoWrapperRenderer': _panel_wrapper,
    'playlistPanelVideoRenderer': _panel,
    'tileRenderer': _tile,
}


def _items(data, shelf_keys=None):
    """Parse item renderers in the given shelves (or the whole response)."""
    if shelf_keys is None:
        roots = [data]
    else:
        wanted = shelf_keys | {'appendContinuationItemsAction'} if isinstance(shelf_keys, frozenset) else frozenset(shelf_keys) | {'appendContinuationItemsAction'}
        roots = [node for _, node in _find(data, wanted)]
    items = []
    for root in roots:
        for key, renderer in _find(root, _ITEM_KEYS):
            raw = _PARSERS[key](renderer)
            if raw and raw['kind'] and raw['id']:
                items.append(raw)
    return items


def _next_token(data, shelf_keys=None):
    """Return (token, legacy) for the next page of the given shelves."""
    if shelf_keys is None:
        for key, node in _find(data, _CONT_KEYS):
            token = _str(node.get('continuation') or node.get('token'))
            if token:
                return token, key != 'continuationCommand'
        return '', False
    wanted = shelf_keys | {'appendContinuationItemsAction'} if isinstance(shelf_keys, frozenset) else frozenset(shelf_keys) | {'appendContinuationItemsAction'}
    for _, shelf in _find(data, wanted):
        token = _shelf_token(shelf, shelf.get('contents') or shelf.get('continuationItems'))
        if token[0]:
            return token
    return '', False


def _shelf_token(shelf, items):
    """Return (token, legacy) for the next page of one shelf or grid."""
    for entry in _list(shelf.get('continuations')):
        for name in ('nextContinuationData', 'nextRadioContinuationData'):
            token = _str(_get(entry, name, 'continuation'))
            if token:
                return token, True
    for item in reversed(_list(items)):
        command = _first(_get(item, 'continuationItemRenderer'), 'continuationCommand')
        token = _str(_get(command, 'token'))
        if token:
            return token, False
    return '', False


def _tv_grid(data):
    """Return the tile grid of a TVHTML5 library page or continuation, or None for another layout."""
    grid = _get(data, 'continuationContents', 'gridContinuation')
    if isinstance(grid, dict):
        return grid
    grid = _get(data, 'continuationContents', 'tvSurfaceContentContinuation', 'content', 'gridRenderer')
    if isinstance(grid, dict):
        return grid
    content = _get(data, 'contents', 'tvBrowseRenderer', 'content')
    grid = _get(content, 'tvSurfaceContentRenderer', 'content', 'gridRenderer')
    if not isinstance(grid, dict):
        grid = _get(content, 'gridRenderer')
    return grid if isinstance(grid, dict) else None


def _tv_layout_name(data):
    """Renderer name of a TVHTML5 page body, for the unknown-layout log line."""
    content = _get(data, 'contents', 'tvBrowseRenderer', 'content')
    node = _get(content, 'tvSurfaceContentRenderer', 'content') if isinstance(content, dict) else None
    for candidate in (node, content, data.get('contents'), data):
        if isinstance(candidate, dict) and candidate:
            return next(iter(candidate))
    return ''


def _tv_next_token(data, _shelf_keys=None):
    """Next-page token of a TVHTML5 library page: the grid's or the selected tab's token, else the generic walk."""
    grid = _tv_grid(data)
    if grid is not None:
        return _shelf_token(grid, grid.get('items'))
    tabs = _tv_tabs(data)
    if tabs is None:
        return _next_token(data, None)
    for tab in tabs:
        body = _tv_tab_body(tab) if tab.get('selected') is True else None
        if body:
            return _tv_body_token(body)
    return '', False


def _tv_tabs(data):
    """Tab renderers of a tabbed TVHTML5 page (tvSecondaryNavRenderer), or None for another layout."""
    nav = _get(data, 'contents', 'tvBrowseRenderer', 'content', 'tvSecondaryNavRenderer')
    if not isinstance(nav, dict):
        return None
    tabs = []
    for section in _list(nav.get('sections')):
        for tab in _list(_get(section, 'tvSecondaryNavSectionRenderer', 'tabs')):
            renderer = _get(tab, 'tabRenderer') or _get(tab, 'expandableTabRenderer')
            if isinstance(renderer, dict):
                tabs.append(renderer)
    return tabs


def _tv_tab_body(tab):
    """Inline content of a tab, or None when the tab loads the content on demand."""
    content = _dict(tab.get('content'))
    surface = content.get('tvSurfaceContentRenderer')
    body = _get(surface, 'content') if isinstance(surface, dict) else content
    return body if isinstance(body, dict) and body else None


def _tv_body_token(body):
    """Return (token, legacy) for the next page of a tab's inline content."""
    grid = body.get('gridRenderer')
    if isinstance(grid, dict):
        return _shelf_token(grid, grid.get('items'))
    return _next_token(body, None)


def _tv_tab_requests(tab, browse_id):
    """Requests that load a tab's content: the TV app's reload continuation, then the tab's browse endpoint.

    Only tabs of the same library page qualify; a tab that opens another page lists other items.
    """
    requests = []
    reload_token = _str(_get(tab, 'content', 'tvSurfaceContentRenderer', 'continuation',
                             'reloadContinuationData', 'continuation'))
    if reload_token:
        requests.append({'continuation': reload_token})
    tab_id, _, params = _browse_info(tab.get('endpoint'))
    if tab_id == browse_id and params:
        requests.append({'browseId': tab_id, 'params': params})
    return requests


def _params_text(params):
    """Base64 protobuf browse params as Latin-1 text, to find an ID inside; '' when params do not decode."""
    raw = urllib.parse.unquote(params)
    try:
        return base64.urlsafe_b64decode(raw + '=' * (-len(raw) % 4)).decode('latin-1')
    except ValueError:
        return ''


def _tv_tab_item(tab):
    """Item of a tab that stands for one channel (TV subscriptions layout), else None for a section tab.

    A channel tab has the channel's thumbnail; the tab endpoint opens the channel, or the list page with the
    channel ID in the params. The item has no kind when the tab names no channel.
    """
    thumbnails = _thumbs(tab.get('thumbnail'))
    if not thumbnails:
        return None
    browse_id, page_type, params = _browse_info(tab.get('endpoint'))
    kind = _browse_kind(browse_id, page_type)
    if not kind:
        match = _CHANNEL_ID_RE.search(_params_text(params))
        browse_id, kind, params = (match.group(0), 'artist', '') if match else ('', '', '')
    title = _str(tab.get('title')) or _text(tab.get('title'))
    return _raw(kind, title, _parse_runs([]), thumbnails, browse_id=browse_id, params=params)


_SKELETON_SKIP = frozenset(('responseContext', 'frameworkUpdates', 'trackingParams', 'clickTrackingParams',
                            'loggingDirectives', 'accessibility', 'accessibilityData', 'thumbnails'))


def _skeleton(node, depth):
    """Key names and list lengths of a JSON tree (first list entry only), without any values."""
    if isinstance(node, list):
        return '[%d]%s' % (len(node), _skeleton(node[0], depth) if node else '')
    if not isinstance(node, dict) or depth <= 0:
        return ''
    parts = [(key if _KEY_RE.match(key) else '?') + _skeleton(value, depth - 1)
             for key, value in node.items()
             if key not in _SKELETON_SKIP and isinstance(value, (dict, list))]
    return '{%s}' % ','.join(parts) if parts else ''


def _tv_structure(data):
    """Structure of a TV library page for the log, with no user data: key names, list lengths and tab facts.

    Tab titles are not logged: in the subscriptions layout every tab title is a channel name.
    """
    body = _get(data, 'contents', 'tvBrowseRenderer', 'content')
    text = _skeleton(body if isinstance(body, dict) else data, 11)
    if len(text) > 1500:
        text = text[:1500] + '...'
    tabs = _tv_tabs(data)
    if tabs is None:
        return text
    facts = []
    for index, tab in enumerate(tabs[:30]):
        tab_id, _, params = _browse_info(tab.get('endpoint'))
        body = _tv_tab_body(tab)
        facts.append('#%d selected=%d thumbnail=%d content=%s reload=%d browse=%s params=%d' % (
            index, tab.get('selected') is True, bool(_thumbs(tab.get('thumbnail'))),
            next(iter(body)) if body else '-',
            bool(_get(tab, 'content', 'tvSurfaceContentRenderer', 'continuation', 'reloadContinuationData')),
            tab_id if tab_id.startswith('FE') else (tab_id[:2] + '*' if tab_id else '-'), bool(params)))
    return '%s; tabs=%d: %s' % (text, len(tabs), ', '.join(facts))


def _header(data):
    for _, header in _find(data, _HEADER_KEYS):
        info = _parse_runs(_runs(header.get('subtitle')))
        strapline = _parse_runs(_runs(header.get('straplineTextOne')))
        artists = info['artists'] or strapline['artists']
        if not artists and strapline['texts']:
            artists = [{'name': strapline['texts'][0], 'id': ''}]
        description = header.get('description')
        return {
            'title': _text(header.get('title')),
            'artists': artists,
            'year': info['year'],
            'texts': info['texts'],
            'count': _count(_text(header.get('secondSubtitle'))),
            'description': (_text(description)
                            or _text(_get(description, 'musicDescriptionShelfRenderer', 'description'))),
            'subscribers': _text(_first(header, 'subscriberCountText')),
            'thumbnails': _thumbs(header.get('thumbnail'), header.get('foregroundThumbnail')),
        }
    return {'title': '', 'artists': [], 'year': 0, 'texts': [], 'count': 0,
            'description': '', 'subscribers': '', 'thumbnails': []}


def _carousel_header(shelf):
    header = _dict(_get(shelf, 'header', 'musicCarouselShelfBasicHeaderRenderer'))
    title_runs = _runs(header.get('title'))
    more = _browse_info(_get(title_runs, 0, 'navigationEndpoint'))
    if not more[0]:
        more = _browse_info(_get(header, 'moreContentButton', 'buttonRenderer', 'navigationEndpoint'))
    return _text(header.get('title')), more


def _names(artists):
    return ', '.join(artist['name'] for artist in artists if artist.get('name'))


def _track(raw):
    artists = raw['artists']
    if not artists:
        fallback = next((text for text in raw['texts'] if not _COUNT_RE.match(text)), '')
        artists = [{'name': fallback, 'id': ''}] if fallback else []
    return models.normalize_track({
        'video_id': raw['video_id'],
        'title': raw['title'],
        'artists': artists,
        'album': raw['album'] or '',
        'duration': raw['duration'],
        'year': raw['year'],
        'track_number': raw['track_number'],
        'thumbnail': raw['thumbnail'],
        'is_video': raw['music_video_type'] in _VIDEO_TYPES or raw['label'] == 'video',
        'video_counterpart_id': raw['video_counterpart_id'],
        'set_video_id': raw['set_video_id'],
    })


def _collection(raw, kind):
    return models.normalize_collection({
        'id': raw['id'],
        'title': raw['title'],
        'subtitle': _names(raw['artists']) or ' \u2022 '.join(raw['texts']),
        'year': raw['year'],
        'thumbnail': raw['thumbnail'],
        'playlist_id': raw['playlist_id'],
        'params': raw['params'],
    }, kind)


def _dedupe_key(track):
    return (' '.join(track['title'].lower().split()), track['duration'] // 3)


def _words(text):
    text = unicodedata.normalize('NFKD', str(text or '').casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(
        char for char in text if not unicodedata.combining(char))))


def _contains(haystack, needle):
    return bool(needle) and (' %s ' % needle) in (' %s ' % haystack)


def _score_video(raw, core, artist, original):
    """Score one official-music-video candidate; None when it is another song."""
    title = _words(raw['title'])
    channel = _words(_names(raw['artists']))
    if not _contains(title, core):
        return None
    compact_artist = artist.replace(' ', '')
    compact_channel = channel.replace(' ', '')
    if not (_contains(title, artist) or _contains(channel, artist)
            or (compact_artist and compact_artist in compact_channel)):
        return None
    label = ' '.join(title.replace(core, ' ', 1).replace(artist, ' ', 1).split())
    is_omv = raw['music_video_type'] == 'MUSIC_VIDEO_TYPE_OMV'
    is_vevo = compact_channel.endswith('vevo')
    own_channel = channel == artist
    if not (is_omv or is_vevo or own_channel or 'official' in label.split()
            or _contains(label, 'music video')):
        return None
    score = 100
    if _contains(label, 'official music video'):
        score += 60
    elif _contains(label, 'official video'):
        score += 40
    elif _contains(label, 'music video'):
        score += 20
    elif _contains(label, 'official'):
        score += 10
    score += 40 if is_omv else 0
    score += 30 if is_vevo else 0
    score += 20 if own_channel else 0
    for term in _VIDEO_PENALTIES:
        if _contains(label, term) and not _contains(original, term):
            score -= 80
    return score


_PREMIUM_POSITIVE_PHRASES = (
    'your premium benefits',
    'youtube premium benefits',
    'music premium benefits',
    'manage premium',
    'premium membership',
    'premium member',
)
_PREMIUM_UPSELL_PHRASES = (
    'get youtube premium',
    'get music premium',
    'try youtube premium',
    'try music premium',
    'upgrade to premium',
    'subscribe to premium',
    'free trial',
)


def _parse_account_menu(data):
    """Extract account display name, handle, and Premium status from account_menu JSON."""
    name = ''
    handle = ''
    byline = ''
    for _, header in _find(data, _ACTIVE_ACCT_KEYS):
        name = _text(header.get('accountName')) or name
        handle = _text(header.get('channelHandle')) or handle
        byline = _text(header.get('accountByline')) or byline
        break
    if not name:
        first_item = None
        for _, item in _find(data, _ACCT_ITEM_KEYS):
            if first_item is None:
                first_item = item
            if item.get('isSelected'):
                name = _text(item.get('accountName')) or name
                handle = _text(item.get('channelHandle')) or handle
                byline = _text(item.get('accountByline')) or byline
                break
        if not name and first_item is not None:
            name = _text(first_item.get('accountName')) or name
            handle = _text(first_item.get('channelHandle')) or handle
            byline = _text(first_item.get('accountByline')) or byline
    if handle and not handle.startswith('@'):
        handle = '@' + handle

    saw_premium = False
    saw_upsell = False
    byline_low = byline.casefold()
    if 'premium' in byline_low and not any(p in byline_low for p in _PREMIUM_UPSELL_PHRASES):
        saw_premium = True

    for _, link in _find(data, _PREMIUM_NODE_KEYS):
        text = ' '.join(part for part in (
            _text(link.get('title')),
            _text(link.get('text')),
            _str(link.get('label')),
            _text(link.get('subtitle')),
        ) if part).casefold()
        if not text:
            continue
        if any(phrase in text for phrase in _PREMIUM_UPSELL_PHRASES):
            saw_upsell = True
        elif any(phrase in text for phrase in _PREMIUM_POSITIVE_PHRASES):
            saw_premium = True

    if saw_premium and not saw_upsell:
        premium = 'yes'
    elif saw_upsell and not saw_premium:
        premium = 'no'
    else:
        premium = 'unknown'

    return {'name': name, 'handle': handle, 'premium': premium}


def _premium_formats(player):
    """Return (audio formats, 256 kbps Premium audio formats) of an OK player response."""
    if not isinstance(player, dict) or _get(player, 'playabilityStatus', 'status') != 'OK':
        return [], []
    audio = [fmt for fmt in _list(_get(player, 'streamingData', 'adaptiveFormats'))
             if isinstance(fmt, dict) and _str(fmt.get('mimeType')).startswith('audio/')]
    premium = [fmt for fmt in audio
               if fmt.get('itag') in PREMIUM_AUDIO_ITAGS or _int(fmt.get('bitrate')) >= 220000]
    return audio, premium


class YTMClient(object):
    """YouTube Music catalog, account, and playback resolution."""

    def __init__(self, language='en', region='US', oauth=None, opener=None, get_opener=None, log=None):
        self.language = language or 'en'
        self.region = region or 'US'
        self.oauth = oauth
        self._opener = opener or _default_opener
        self._get_opener = get_opener
        self._log = log or (lambda msg: None)
        self._tv_logged = set()

    # --- Transport ---

    def _post(self, client_name, endpoint, payload, suffix='', token=None, hl=None, idempotent=True):
        config = CLIENTS[client_name]
        client = dict(config['client'], hl=hl or self.language, gl=self.region)
        body = {'context': {'client': client}}
        if config.get('params'):
            body['params'] = config['params']
        body.update(payload or {})
        url = config['url'].format(endpoint=endpoint, key=config.get('key', '')) + suffix
        headers = {'Content-Type': 'application/json'}
        headers.update(config['headers'])
        if token:
            headers['Authorization'] = 'Bearer ' + token
            headers['X-Goog-Request-Time'] = str(int(time.time()))
        wire = json.dumps(body, separators=(',', ':')).encode('utf-8')
        try:
            if self._opener is _default_opener:
                raw = _default_opener(url, wire, headers, TIMEOUT, idempotent=idempotent)
            else:
                raw = self._opener(url, wire, headers, TIMEOUT)
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            # URLError and HTTPError are OSError; JSON and UTF-8 errors are ValueError.
            raise InnertubeError('%s %s request failed: %s' % (client_name, endpoint, exc))
        if not isinstance(data, dict):
            raise InnertubeError('%s %s returned no JSON object' % (client_name, endpoint))
        return data

    def _pages(self, client_name, endpoint, payload, shelf_keys, token=None, next_token=_next_token):
        """Yield the first response and each continuation page of the given shelves."""
        data = self._post(client_name, endpoint, payload, token=token)
        seen = set()
        for _ in range(MAX_PAGES):
            yield data
            continuation, legacy = next_token(data, shelf_keys)
            if not continuation or continuation in seen:
                return
            seen.add(continuation)
            if legacy and client_name == 'web_remix':
                quoted = urllib.parse.quote(continuation, safe='')
                data = self._post(client_name, endpoint, payload, token=token,
                                  suffix='&ctoken=%s&continuation=%s' % (quoted, quoted))
            else:
                data = self._post(client_name, endpoint, {'continuation': continuation}, token=token)

    def _browse(self, browse_id, params='', hl=None):
        payload = {'browseId': browse_id}
        if params:
            payload['params'] = params
        return self._post('web_remix', 'browse', payload, hl=hl)

    # --- Signed-out WEB_REMIX catalog ---

    def _search_raws(self, query, filter_type):
        payload = {'query': query}
        if filter_type:
            payload['params'] = SEARCH_PARAMS[filter_type]
        for page in self._pages('web_remix', 'search', payload, _SEARCH_SHELVES):
            yield [_card(card) for _, card in _find(page, _CARD_SHELF_KEYS)] \
                + _items(page, _SEARCH_SHELVES)
            if not filter_type:
                return

    def search(self, query, filter_type=None, limit=40):
        results = {'tracks': [], 'albums': [], 'artists': [], 'playlists': [], 'videos': []}
        if filter_type is not None and filter_type not in SEARCH_PARAMS:
            raise ValueError('Unknown search filter: %s' % filter_type)
        query = str(query or '').strip()
        if not query or limit <= 0:
            return results
        target = _SEARCH_KEYS.get(filter_type)
        seen = set()
        for raws in self._search_raws(query, filter_type):
            for raw in raws:
                if raw['kind'] == 'track':
                    entry = _track(raw)
                    if entry is None:
                        continue
                    if filter_type in ('songs', 'videos'):
                        entry['is_video'] = filter_type == 'videos'
                    key = 'videos' if entry['is_video'] else 'tracks'
                elif raw['kind'] in ('album', 'artist', 'playlist'):
                    key = raw['kind'] + 's'
                    entry = _collection(raw, raw['kind'])
                else:
                    continue
                if (target and key != target) or (key, entry['id']) in seen:
                    continue
                seen.add((key, entry['id']))
                if len(results[key]) < limit:
                    results[key].append(entry)
            if target and len(results[target]) >= limit:
                break
        return results

    def get_charts(self, country=None, videos=True):
        """Chart songs, videos, artists, and chart playlists for a country code.

        With videos=False the video chart playlist loads only when no song chart exists.
        """
        payload = {'browseId': 'FEmusic_charts'}
        if country:
            payload['formData'] = {'selectedValues': [country]}
        # Chart playlist titles follow hl; match English titles, as SmartTube does.
        data = self._post('web_remix', 'browse', payload, hl='en')
        charts = {'songs': [], 'videos': [], 'artists': [], 'playlists': []}
        seen = set()
        for raw in _items(data):
            if raw['kind'] == 'track':
                entry = _track(raw)
                key = 'videos' if entry and entry['is_video'] else 'songs'
            elif raw['kind'] in ('artist', 'playlist'):
                entry = _collection(raw, raw['kind'])
                key = raw['kind'] + 's'
            else:
                continue
            if entry and (key, entry['id']) not in seen:
                seen.add((key, entry['id']))
                charts[key].append(entry)
        # Since 2024 the song and video charts are playlists on the charts page.
        for key, pattern in (('songs', _SONGS_CHART_RE), ('songs', _TRENDING_CHART_RE),
                             ('videos', _VIDEOS_CHART_RE), ('videos', _TRENDING_CHART_RE)):
            if charts[key] or (key == 'videos' and not videos and charts['songs']):
                continue
            playlist = next((entry for entry in charts['playlists']
                             if pattern.search(entry['title'])), None)
            if playlist is None:
                continue
            try:
                charts[key] = self.get_playlist(playlist['id'], limit=100)['tracks']
            except InnertubeError:
                continue
            if key == 'videos':
                for track in charts[key]:
                    track['is_video'] = True
        return charts

    def get_explore(self):
        data = self._browse('FEmusic_explore')
        new_releases = []
        for _, shelf in _find(data, _CAROUSEL_KEYS):
            if _carousel_header(shelf)[1][0] == 'FEmusic_new_releases_albums':
                new_releases = [raw for raw in _items(shelf) if raw['kind'] == 'album']
                break
        else:
            new_releases = [raw for raw in _items(data) if raw['kind'] == 'album']
        moods = []
        for _, button in _find(data, _NAV_BTN_KEYS):
            browse_id, _, params = _browse_info(button.get('clickCommand'))
            if browse_id == 'FEmusic_moods_and_genres_category' and params:
                mood = models.normalize_collection(
                    {'id': params, 'title': _text(button.get('buttonText')), 'params': params}, 'mood')
                if mood:
                    moods.append(mood)
        return {'new_releases': [_collection(raw, 'album') for raw in new_releases], 'moods': moods}

    def get_mood_playlists(self, params):
        data = self._browse('FEmusic_moods_and_genres_category', params=params)
        playlists, seen = [], set()
        for raw in _items(data):
            if raw['kind'] == 'playlist' and raw['id'] not in seen:
                seen.add(raw['id'])
                playlists.append(_collection(raw, 'playlist'))
        return playlists

    def get_album(self, browse_id):
        data = self._browse(browse_id)
        header = _header(data)
        art = _art(header['thumbnails'])
        tracks = []
        for position, raw in enumerate(_items(data, _ALBUM_SHELVES), 1):
            if raw['kind'] != 'track':
                continue
            raw['album'] = {'name': header['title'], 'id': browse_id}
            raw['year'] = raw['year'] or header['year']
            raw['thumbnail'] = art or raw['thumbnail']
            raw['artists'] = raw['artists'] or header['artists']
            raw['track_number'] = raw['track_number'] or position
            track = _track(raw)
            if track:
                tracks.append(track)
        if not header['title'] and not tracks:
            raise InnertubeError('Album %s not found' % browse_id)
        playlist_id = _find_album_playlist_id(data)
        album = models.normalize_collection({
            'id': browse_id,
            'title': header['title'],
            'subtitle': _names(header['artists']),
            'year': header['year'],
            'track_count': len(tracks),
            'thumbnail': art,
            'playlist_id': playlist_id,
        }, 'album')
        album['artist_id'] = next((a['id'] for a in header['artists'] if a.get('id')), '')
        return {'album': album, 'tracks': tracks}

    def _artist_page(self, channel_id):
        data = self._browse(channel_id)
        header = _header(data)
        name = header['title']
        top_songs, top_playlist = [], ''
        for _, shelf in _find(data, _ALBUM_SHELVES):
            more = _browse_info(_get(_runs(shelf.get('title')), 0, 'navigationEndpoint'))
            top_playlist = _strip_vl(more[0]) if more[0].startswith('VL') else ''
            for raw in _items(shelf):
                if raw['kind'] == 'track':
                    raw['artists'] = raw['artists'] or [{'name': name, 'id': channel_id}]
                    track = _track(raw)
                    if track:
                        top_songs.append(track)
            break
        # Carousel titles are localized; English titles decide, then YouTube's order
        # (albums before singles).
        slots = {}
        for _, shelf in _find(data, _CAROUSEL_KEYS):
            title, more = _carousel_header(shelf)
            raws = [raw for raw in _items(shelf) if raw['kind'] == 'album']
            if not raws or title.casefold() in _OTHER_RELEASES:
                continue
            if 'single' in title.casefold():
                slot = 'singles'
            elif 'albums' not in slots:
                slot = 'albums'
            else:
                slot = 'singles'
            slots.setdefault(slot, (raws, more))
        artist = models.normalize_collection({
            'id': channel_id,
            'title': name,
            'subtitle': header['subscribers'],
            'thumbnail': _art(header['thumbnails']),
            'playlist_id': top_playlist,
        }, 'artist')
        artist['description'] = header['description']
        return {'artist': artist, 'top_songs': top_songs,
                'albums': slots.get('albums', ([], None)), 'singles': slots.get('singles', ([], None))}

    def get_artist(self, channel_id):
        page = self._artist_page(channel_id)
        name = page['artist']['title']

        def collections(slot):
            out = []
            for raw in slot[0]:
                entry = _collection(raw, 'album')
                entry['subtitle'] = entry['subtitle'] or name
                out.append(entry)
            return out

        return {'artist': page['artist'], 'top_songs': page['top_songs'],
                'albums': collections(page['albums']), 'singles': collections(page['singles'])}

    def _releases(self, slot):
        """Every release of a carousel: the 'More' grid when present, else the carousel."""
        raws, more = slot
        if more and more[0]:
            try:
                full = [raw for raw in _items(self._browse(more[0], params=more[2]))
                        if raw['kind'] == 'album']
            except InnertubeError:
                full = []
            raws = full or raws
        return raws

    def _album_tracks(self, browse_id):
        try:
            return self.get_album(browse_id)['tracks']
        except InnertubeError:
            return []

    def get_artist_all_tracks(self, channel_id, max_albums=25):
        """One flat, deduplicated song list over the artist's albums and singles."""
        page = self._artist_page(channel_id)
        releases, seen_ids = [], set()
        for raw in self._releases(page['albums']) + self._releases(page['singles']):
            if raw['id'] not in seen_ids:
                seen_ids.add(raw['id'])
                releases.append(raw)
        # Stable sort: newest first, albums before singles within one year.
        releases.sort(key=lambda raw: -raw['year'])
        releases = releases[:max(0, int(max_albums))]
        album_tracks = []
        if releases:
            with ThreadPoolExecutor(max_workers=min(_WORKERS, len(releases))) as pool:
                album_tracks = list(pool.map(self._album_tracks, [raw['id'] for raw in releases]))
        merged, seen_keys, seen_videos = [], set(), set()
        for tracks in album_tracks:
            for track in tracks:
                key = _dedupe_key(track)
                if key in seen_keys or track['video_id'] in seen_videos:
                    continue
                seen_keys.add(key)
                seen_videos.add(track['video_id'])
                merged.append(track)
        return merged or page['top_songs']

    def get_playlist(self, playlist_id, limit=200):
        playlist_id = _strip_vl(str(playlist_id or '').strip())
        header = _header({})
        tracks = []
        error = None
        try:
            pages = self._pages('web_remix', 'browse', {'browseId': 'VL' + playlist_id},
                                _PLAYLIST_SHELVES)
            for number, page in enumerate(pages):
                if number == 0:
                    header = _header(page)
                for raw in _items(page, _PLAYLIST_SHELVES):
                    track = _track(raw) if raw['kind'] == 'track' else None
                    if track and len(tracks) < limit:
                        tracks.append(track)
                if len(tracks) >= limit:
                    break
        except InnertubeError as exc:
            error = exc
        if not tracks and self._signed_in():
            # Private playlists and Liked Music are empty for the signed-out client.
            mode_fn = getattr(self.oauth, 'client_mode', None)
            use_data_api = (mode_fn() == 'custom_gcp') if callable(mode_fn) else True
            if use_data_api:
                try:
                    tracks = self.oauth.get_playlist_items_data_api(playlist_id, limit=limit)
                    error = None
                except OAuthError:
                    pass
            if not tracks:
                try:
                    tracks = self._tv_collect('VL' + playlist_id, 'track', limit)
                    if tracks:
                        error = None
                except InnertubeError:
                    pass
        if error is not None and not tracks:
            raise error
        playlist = models.normalize_collection({
            'id': playlist_id,
            'title': header['title'],
            'subtitle': _names(header['artists']) or ' \u2022 '.join(header['texts']),
            'year': header['year'],
            'track_count': header['count'] or len(tracks),
            'thumbnail': _art(header['thumbnails']) or (tracks[0]['thumbnail'] if tracks else ''),
            'playlist_id': playlist_id,
        }, 'playlist')
        if playlist:
            playlist['description'] = header['description']
        return {'playlist': playlist, 'tracks': tracks}

    def get_radio(self, video_id, limit=30):
        """Endless radio queue for a song; the seed song comes first."""
        if not models.valid_video_id(video_id):
            raise ValueError('Invalid video ID: %r' % (video_id,))
        payload = {
            'videoId': video_id,
            'playlistId': 'RDAMVM' + video_id,
            'isAudioOnly': True,
            'enablePersistentPlaylistPanel': True,
            'tunerSettingValue': 'AUTOMIX_SETTING_NORMAL',
            'watchEndpointMusicSupportedConfigs': {'watchEndpointMusicConfig': {
                'hasPersistentPlaylistPanel': True, 'musicVideoType': 'MUSIC_VIDEO_TYPE_ATV'}},
        }
        tracks, seen = [], set()
        for page in self._pages('web_remix', 'next', payload, _RADIO_SHELVES):
            for raw in _items(page, _RADIO_SHELVES):
                track = _track(raw) if raw['kind'] == 'track' else None
                if track and track['video_id'] not in seen:
                    seen.add(track['video_id'])
                    tracks.append(track)
                    if len(tracks) >= limit:
                        return tracks
        return tracks

    def get_tracks(self, video_ids):
        """Return {video_id: track} with full metadata for a list of video IDs.

        Uses the YouTube Music queue endpoint, which resolves up to 100 IDs per call.
        IDs YouTube does not return are missing from the result.
        """
        ids = [v for v in video_ids if models.valid_video_id(v)]
        found = {}
        for start in range(0, len(ids), 100):
            data = self._post('web_remix', 'music/get_queue', {'videoIds': ids[start:start + 100]})
            for raw in _items(data):
                if raw['kind'] == 'track':
                    track = _track(raw)
                    found.setdefault(track['video_id'], track)
        return found

    def find_official_music_video(self, title, artist, audio_video_id=''):
        """Return the video ID of the song's official music video, or None."""
        title = str(title or '').strip()
        artist = str(artist or '').strip()
        if not title:
            return None
        core = _words(_FEAT_RE.sub('', _EXTRA_RE.sub('', title)).strip() or title)
        primary = _words(_ARTIST_SPLIT_RE.split(artist, maxsplit=1)[0] or artist)
        query = ' '.join(part for part in (artist, title, 'official music video') if part)
        raws = next(self._search_raws(query, 'videos'), [])
        best = None
        for index, raw in enumerate(raws):
            if raw['kind'] != 'track' or raw['video_id'] == audio_video_id:
                continue
            score = _score_video(raw, core, primary, _words(title))
            if score is not None and score >= _MIN_VIDEO_SCORE and (best is None or score > best[0]):
                best = (score, index, raw['video_id'])
        return best[2] if best else None

    # --- Signed-in TVHTML5 and Data API v3 ---

    def _signed_in(self):
        if self.oauth is None:
            return False
        try:
            return bool(self.oauth.is_signed_in())
        except OAuthError:
            return False

    def _tv_token(self):
        if not self._signed_in():
            return None
        try:
            return self.oauth.get_access_token()
        except OAuthError:
            return None

    def _tv_collect(self, browse_id, kind, limit, stop_ids=None):
        token = self._tv_token()
        if not token:
            return []
        kinds = ('artist', 'channel') if kind == 'artist' else (kind,)
        known = stop_ids if isinstance(stop_ids, (set, frozenset)) else (set(stop_ids) if stop_ids else None)
        out, seen, first = [], set(), []
        for raws in self._tv_batches(browse_id, kinds, token, first):
            page_count = 0
            page_new = 0
            for raw in raws:
                if raw['kind'] not in kinds or raw['id'] in seen:
                    continue
                entry = _track(raw) if kind == 'track' else _collection(raw, kind)
                if entry:
                    seen.add(raw['id'])
                    out.append(entry)
                    page_count += 1
                    if known is not None and raw['id'] not in known:
                        page_new += 1
                    if len(out) >= limit:
                        return out
            if known is not None and page_count > 0 and page_new == 0:
                return out
        if not out and first and browse_id not in self._tv_logged:
            self._tv_logged.add(browse_id)
            self._log('TV library page %s returned no items; structure: %s' % (browse_id, _tv_structure(first[0])))
        return out

    def _tv_batches(self, browse_id, kinds, token, first):
        """Yield the item lists of a TV library page, one per grid page or tab page; keep the first response."""
        for page in self._pages('tvhtml5', 'browse', {'browseId': browse_id}, None, token=token,
                                next_token=_tv_next_token):
            if not first:
                first.append(page)
            # TV library pages run to megabytes: read the tile grid instead of walking the whole response.
            grid = _tv_grid(page)
            if grid is not None:
                yield _items(_list(grid.get('items')))
                continue
            tabs = _tv_tabs(page)
            if tabs is not None:
                yield from self._tv_tab_batches(browse_id, tabs, kinds, token)
                return
            if browse_id not in self._tv_logged:
                self._tv_logged.add(browse_id)
                self._log('Unknown TV library page layout for %s (%s); parsing the whole response; structure: %s'
                          % (browse_id, _tv_layout_name(page), _tv_structure(page)))
            yield _items(page)

    def _tv_tab_batches(self, browse_id, tabs, kinds, token):
        """Yield the item lists of a tabbed TV library page (tvSecondaryNavRenderer)."""
        channels = []
        sections = []
        for tab in tabs:
            item = _tv_tab_item(tab)
            if item is None:
                sections.append(tab)
            elif item['kind'] in kinds and item['id']:
                channels.append(item)
        if channels:
            # The TV subscriptions layout: the tabs are the list, and each section tab ("All") is their feed.
            yield channels
        requested = set()
        for tab in sections:
            body = _tv_tab_body(tab)
            if body is not None:
                raws = _items(body)
                yield raws
                continuation = _tv_body_token(body)[0]
                if continuation and any(raw['kind'] in kinds for raw in raws):
                    yield from self._tv_tab_pages({'continuation': continuation}, kinds, token)
                continue
            if channels:
                continue
            for payload in _tv_tab_requests(tab, browse_id):
                key = json.dumps(payload, sort_keys=True)
                if key in requested or len(requested) >= MAX_TV_TABS:
                    break
                requested.add(key)
                pages = self._tv_tab_pages(payload, kinds, token)
                try:
                    raws = next(pages, None)
                except InnertubeError as exc:
                    self._log('TV library tab of %s did not load: %s' % (browse_id, exc))
                    continue
                if raws is not None:
                    yield raws
                    yield from pages
                break

    def _tv_tab_pages(self, payload, kinds, token):
        """Yield the item lists of one tab's content while the pages hold items of the wanted kinds."""
        for page in self._pages('tvhtml5', 'browse', payload, None, token=token, next_token=_tv_next_token):
            grid = _tv_grid(page)
            raws = _items(_list(grid.get('items'))) if grid is not None else _items(page)
            yield raws
            if not any(raw['kind'] in kinds for raw in raws):
                return

    def get_liked_songs(self, limit=100, stop_ids=None):
        if not self._signed_in():
            return []
        mode_fn = getattr(self.oauth, 'client_mode', None)
        use_data_api = (mode_fn() == 'custom_gcp') if callable(mode_fn) else True
        if use_data_api:
            try:
                if stop_ids is not None:
                    try:
                        tracks = self.oauth.get_liked_songs(limit=limit, stop_ids=stop_ids)
                    except TypeError:
                        tracks = self.oauth.get_liked_songs(limit=limit)
                else:
                    tracks = self.oauth.get_liked_songs(limit=limit)
                if tracks:
                    return tracks
            except OAuthError:
                pass
        return self._tv_collect('FEmusic_liked_videos', 'track', limit, stop_ids=stop_ids)

    def get_library_playlists(self, limit=50):
        return self._tv_collect('FEmusic_liked_playlists', 'playlist', limit)

    def get_library_albums(self, limit=50):
        return self._tv_collect('FEmusic_liked_albums', 'album', limit)

    def get_library_artists(self, limit=50):
        # TVHTML5 answers FEmusic_library_corpus_track_artists (the WEB_REMIX library artists) with HTTP 400;
        # the TV artist list is the subscribed-artists page.
        return self._tv_collect('FEmusic_library_corpus_artists', 'artist', limit)

    def _tv_action(self, endpoint, payload):
        token = self._tv_token()
        if not token:
            return False
        try:
            self._post('tvhtml5', endpoint, payload, token=token, idempotent=False)
        except InnertubeError:
            return False
        return True

    def rate_song(self, video_id, rating='LIKE'):
        endpoint = RATING_ENDPOINTS.get(str(rating or '').upper())
        if endpoint is None:
            raise ValueError('Unknown rating: %s' % rating)
        return self._tv_action(endpoint, {'target': {'videoId': video_id}})

    def subscribe_artist(self, channel_id, subscribe=True):
        endpoint = 'subscription/subscribe' if subscribe else 'subscription/unsubscribe'
        return self._tv_action(endpoint, {'channelIds': [channel_id]})

    def get_account_info(self, access_token=None):
        """Fetch active TVHTML5 account name, handle, and Premium indicator."""
        token = access_token or self._tv_token()
        if not token:
            return {}
        data = self._post('tvhtml5', 'account/accounts_list', {}, token=token, hl='en')
        return _parse_account_menu(data)

    # --- Playback stream resolution ---

    def player_responses(self, video_id):
        """Yield (client_name, response) for each player client that can play the video."""
        for client_name in PLAYER_CLIENT_ORDER:
            try:
                data = self._post(client_name, 'player', {
                    'videoId': video_id, 'contentCheckOk': True, 'racyCheckOk': True})
            except InnertubeError:
                continue
            if _get(data, 'playabilityStatus', 'status') == 'OK':
                yield client_name, data

    def _audio_rank_key(self, preferred):
        pref_itags = PREFERRED_AUDIO_ITAGS[preferred]

        def rank(fmt):
            mime = _str(fmt.get('mimeType'))
            family = 'opus' if 'opus' in mime else 'aac' if 'mp4a' in mime else ''
            itag = fmt.get('itag')
            try:
                itag_order = pref_itags.index(itag)
            except ValueError:
                itag_order = len(pref_itags)
            return (
                0 if family == preferred else 1 if family else 2,
                1 if _get(fmt, 'audioTrack', 'audioIsDefault') is False else 0,
                1 if fmt.get('isDrc') else 0,
                -_int(fmt.get('bitrate')),
                itag_order,
            )

        return rank

    def _tv_player_request(self, video_id, token, js_solver=None):
        """Request authenticated TVHTML5 player payload using Samsung SmartTV YTM origin."""
        sts = 20788
        client_version = TV_PLAYER_CLIENT_VERSION
        if js_solver is not None:
            try:
                sts = int(js_solver.get_sts() or 20788)
            except Exception:
                sts = 20788
            get_ver = getattr(js_solver, 'get_client_version', None)
            if callable(get_ver):
                try:
                    client_version = str(get_ver() or TV_PLAYER_CLIENT_VERSION)
                except Exception:
                    client_version = TV_PLAYER_CLIENT_VERSION

        payload = {
            'context': {
                'client': {
                    'clientName': 'TVHTML5',
                    'clientVersion': client_version,
                    'hl': self.language,
                    'gl': self.region,
                    'deviceMake': 'Samsung',
                    'deviceModel': 'SmartTV',
                    'userAgent': TV_PLAYER_USER_AGENT,
                },
                'user': {'lockedSafetyMode': False},
            },
            'videoId': video_id,
            'contentCheckOk': True,
            'racyCheckOk': True,
            'playbackContext': {
                'contentPlaybackContext': {
                    'signatureTimestamp': sts,
                },
            },
        }
        headers = {
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + token,
            'X-Goog-Request-Time': str(int(time.time())),
            'User-Agent': TV_PLAYER_USER_AGENT,
            'Origin': 'https://music.youtube.com',
            'X-Origin': 'https://music.youtube.com',
            'X-YouTube-Client-Name': '7',
            'X-YouTube-Client-Version': client_version,
        }
        url = MUSIC_URL.format(endpoint='player', key=WEB_REMIX_KEY)
        try:
            raw = self._opener(url, json.dumps(payload, separators=(',', ':')).encode('utf-8'), headers, TIMEOUT)
            data = json.loads(raw)
        except (OSError, ValueError):
            return None, client_version
        if not isinstance(data, dict):
            return None, client_version
        return data, client_version

    def probe_premium_audio(self, access_token=None, js_solver=None, probe_video_id=PREMIUM_PROBE_VIDEO_ID):
        """Probe whether the signed-in TVHTML5 session offers 256 kbps Premium formats."""
        token = access_token or self._tv_token()
        if not token:
            return 'unknown'
        data, _cv = self._tv_player_request(probe_video_id, token, js_solver=js_solver)
        audio_formats, premium_formats = _premium_formats(data)
        if not audio_formats:
            return 'unknown'
        return 'yes' if premium_formats else 'no'

    def resolve_tv_premium_audio(self, video_id, preferred_codec='opus', js_solver=None, allow_sabr=True):
        """Try authenticated TVHTML5 player for 256 kbps Premium audio (itag 774 / 141)."""
        return self._tv_premium_audio(video_id, preferred_codec, js_solver, allow_sabr)[0]

    def _tv_premium_audio(self, video_id, preferred_codec, js_solver, allow_sabr):
        """Return (stream info or None, True when the player answered OK with audio but no 256 kbps format)."""
        token = self._tv_token()
        if not token:
            return None, False
        preferred = 'aac' if preferred_codec == 'aac' else 'opus'
        data, client_version = self._tv_player_request(video_id, token, js_solver=js_solver)
        audio_formats, premium_formats = _premium_formats(data)
        if not premium_formats:
            return None, bool(audio_formats)

        streaming = _dict(data.get('streamingData'))
        rank = self._audio_rank_key(preferred)

        best = min(premium_formats, key=rank)
        itag = best.get('itag')
        mime = _str(best.get('mimeType')).split(';')[0].strip() or ('audio/mp4' if itag == 141 else 'audio/webm')
        duration = (_seconds(_str(best.get('approxDurationMs'))) // 1000
                    or _seconds(_get(data, 'videoDetails', 'lengthSeconds')))
        bitrate = _int(best.get('bitrate'))
        raw_cl = _str(best.get('contentLength'))
        content_length = int(raw_cl) if (raw_cl.isascii() and raw_cl.isdigit()) else _int(best.get('contentLength'))
        track_lufs, loudness_db = _extract_loudness(data, best)

        # 1. Direct URL or signatureCipher when present.
        direct_url = _str(best.get('url'))
        if direct_url:
            if js_solver is not None:
                try:
                    direct_url = js_solver.decipher_url(direct_url)
                except Exception:
                    pass
            return {
                'url': direct_url,
                'mime': mime,
                'itag': itag,
                'bitrate': bitrate,
                'duration': duration,
                'track_lufs': track_lufs,
                'loudness_db': loudness_db,
                'headers': {'User-Agent': TV_PLAYER_USER_AGENT},
                'client': 'tvhtml5',
                'transport': 'direct',
                'tier': 'premium_256k',
            }, False

        cipher = _str(best.get('signatureCipher') or best.get('cipher'))
        if cipher and js_solver is not None:
            try:
                solved_url = js_solver.decipher_signature_cipher(cipher)
                return {
                    'url': solved_url,
                    'mime': mime,
                    'itag': itag,
                    'bitrate': bitrate,
                    'duration': duration,
                    'track_lufs': track_lufs,
                    'loudness_db': loudness_db,
                    'headers': {'User-Agent': TV_PLAYER_USER_AGENT},
                    'client': 'tvhtml5',
                    'transport': 'direct',
                    'tier': 'premium_256k',
                }, False
            except Exception:
                pass

        # 2. SABR / UMP transport (serverAbrStreamingUrl + ustreamerConfig).
        sabr_url = _str(streaming.get('serverAbrStreamingUrl'))
        ustreamer = (
            _str(streaming.get('ustreamerConfig'))
            or _str(_get(data, 'playerConfig', 'mediaCommonConfig',
                         'mediaUstreamerRequestConfig', 'videoPlaybackUstreamerConfig'))
        )
        if allow_sabr and sabr_url and ustreamer:
            if js_solver is not None:
                try:
                    sabr_url = js_solver.decipher_url(sabr_url)
                except Exception:
                    return None, False
            return {
                'transport': 'sabr',
                'sabr_url': sabr_url,
                'ustreamer_config': ustreamer,
                'mime': mime,
                'itag': itag,
                'last_modified': _str(best.get('lastModified')) or '0',
                'xtags': _str(best.get('xtags')),
                'bitrate': bitrate,
                'duration': duration,
                'content_length': content_length,
                'track_lufs': track_lufs,
                'loudness_db': loudness_db,
                'client_version': client_version,
                'hl': self.language,
                'gl': self.region,
                'headers': {'User-Agent': TV_PLAYER_USER_AGENT},
                'client': 'tvhtml5',
                'tier': 'premium_256k',
            }, False
        return None, False

    def resolve_standard_audio_stream(self, video_id, preferred_codec='opus'):
        """Resolve signed-out direct audio stream (Opus ~165 kbps / AAC ~131 kbps)."""
        preferred = 'aac' if preferred_codec == 'aac' else 'opus'
        rank = self._audio_rank_key(preferred)

        for client_name, data in self.player_responses(video_id):
            # Ciphered formats carry signatureCipher instead of url.
            formats = [fmt for fmt in _list(_get(data, 'streamingData', 'adaptiveFormats'))
                       if isinstance(fmt, dict) and _str(fmt.get('url'))
                       and _str(fmt.get('mimeType')).startswith('audio/')]
            if not formats:
                continue
            best = min(formats, key=rank)
            duration = (_seconds(_str(best.get('approxDurationMs'))) // 1000
                        or _seconds(_get(data, 'videoDetails', 'lengthSeconds')))
            itag = best.get('itag')
            tier = 'premium_256k' if (itag in PREMIUM_AUDIO_ITAGS or _int(best.get('bitrate')) >= 220000) else 'standard'
            track_lufs, loudness_db = _extract_loudness(data, best)
            return {
                'url': best['url'],
                'mime': best['mimeType'].split(';')[0].strip(),
                'itag': itag,
                'bitrate': _int(best.get('bitrate')),
                'duration': duration,
                'track_lufs': track_lufs,
                'loudness_db': loudness_db,
                'headers': {'User-Agent': CLIENTS[client_name]['headers']['User-Agent']},
                'client': client_name,
                'transport': 'direct',
                'tier': tier,
            }
        raise InnertubeError('No playable audio stream for %s' % video_id)

    def resolve_audio_stream(self, video_id, preferred_codec='opus', js_solver=None, allow_sabr=False):
        """Resolve 256 kbps Premium audio when allowed, else standard audio.

        A standard result carries premium_absent=True when the TV player answered OK without any
        256 kbps format, so the caller can check whether the account has Premium at all.
        """
        premium_absent = False
        if allow_sabr and self._signed_in():
            premium, premium_absent = self._tv_premium_audio(video_id, preferred_codec, js_solver, True)
            if premium is not None:
                return premium
        info = self.resolve_standard_audio_stream(video_id, preferred_codec=preferred_codec)
        if premium_absent:
            info['premium_absent'] = True
        return info

    def resolve_video_playback(self, video_id):
        for client_name, data in self.player_responses(video_id):
            streaming = _dict(data.get('streamingData'))
            # DASH needs the init and index byte ranges of each adaptive stream.
            adaptive = [fmt for fmt in _list(streaming.get('adaptiveFormats'))
                        if isinstance(fmt, dict) and _str(fmt.get('url'))
                        and fmt.get('initRange') and fmt.get('indexRange')]
            hls_url = _str(streaming.get('hlsManifestUrl'))
            progressive = sorted(
                (fmt for fmt in _list(streaming.get('formats'))
                 if isinstance(fmt, dict) and _str(fmt.get('url'))),
                key=lambda fmt: _int(fmt.get('height')), reverse=True)
            if not (adaptive or hls_url or progressive):
                continue
            details = _dict(data.get('videoDetails'))
            return {
                'adaptive_formats': adaptive,
                'hls_url': hls_url,
                'progressive_url': progressive[0]['url'] if progressive else '',
                'duration': _seconds(details.get('lengthSeconds')),
                'headers': {'User-Agent': CLIENTS[client_name]['headers']['User-Agent']},
                'client': client_name,
                'video_details': details,
            }
        raise InnertubeError('No playable video stream for %s' % video_id)
