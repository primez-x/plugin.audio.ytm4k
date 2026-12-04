# -*- coding: utf-8 -*-
"""
    YTM4K - SponsorBlock skip segments for music videos.

    The client asks with the first four hex digits of the SHA-256 of the
    video ID, so the server never learns which video plays. Parsers are
    pure functions; the fetcher takes an injectable opener
    (callable(url) -> bytes) so tests need no network and no Kodi.

    SPDX-License-Identifier: GPL-2.0-only
"""

import hashlib
import io
import json
import math
import re
import urllib.error
import urllib.parse

import http_pool

SPONSORBLOCK_API = 'https://sponsor.ajay.app/api/skipSegments/{prefix}'

# The categories that matter in music: talk before or after the song,
# intros, outros and ads.
DEFAULT_CATEGORIES = ('music_offtopic', 'intro', 'outro', 'sponsor', 'selfpromo')

_USER_AGENT = 'YTM4K-Kodi'
_TIMEOUT = 10
_VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')

_CATEGORY_GROUPS = {
    'sponsorblock_music_offtopic': ('music_offtopic',),
    'sponsorblock_intro_outro': ('intro', 'outro'),
    'sponsorblock_sponsor': ('sponsor', 'selfpromo'),
}


def _default_get(url):
    status, resp_headers, raw = http_pool.request(
        'GET', url, headers={'User-Agent': _USER_AGENT}, timeout=_TIMEOUT, accept_gzip=True,
    )
    if status >= 400:
        raise urllib.error.HTTPError(url, status, 'HTTP %d' % status, resp_headers, io.BytesIO(raw))
    return raw


def categories_for(settings):
    """Map the add-on SponsorBlock settings to API categories.

    settings is a plain dict so the service and tests share this logic;
    an empty list means SponsorBlock is off.
    """
    if not settings.get('sponsorblock', True):
        return []
    categories = []
    for setting_id, group in _CATEGORY_GROUPS.items():
        if settings.get(setting_id, True):
            categories.extend(group)
    return categories


def _seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except OverflowError:
        return None


def parse_segments(data, video_id):
    """Extract sorted skip segments for video_id from a hash-prefix response.

    The response is a list of per-video objects for every video whose hash
    shares the prefix; only the entry for video_id counts.
    """
    segments = []
    if not isinstance(data, list):
        return segments
    for entry in data:
        if not isinstance(entry, dict) or entry.get('videoID') != video_id:
            continue
        raw_segments = entry.get('segments')
        for segment in raw_segments if isinstance(raw_segments, list) else []:
            if not isinstance(segment, dict) or segment.get('actionType') not in (None, 'skip'):
                continue
            span = segment.get('segment')
            if not isinstance(span, (list, tuple)) or len(span) != 2:
                continue
            start, end = _seconds(span[0]), _seconds(span[1])
            if start is None or end is None or not 0 <= start < end < math.inf:
                continue
            category, uuid = segment.get('category'), segment.get('UUID')
            segments.append({
                'category': category if isinstance(category, str) else '',
                'start': start,
                'end': end,
                'uuid': uuid if isinstance(uuid, str) else '',
            })
    segments.sort(key=lambda item: (item['start'], item['end']))
    return segments


def fetch_segments(video_id, categories=DEFAULT_CATEGORIES, opener=None):
    """Fetch the skip segments of video_id with the privacy hash-prefix API."""
    categories = list(categories or [])
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id) or not categories:
        return []
    prefix = hashlib.sha256(video_id.encode('utf-8')).hexdigest()[:4]
    query = urllib.parse.urlencode({
        'categories': json.dumps(categories),
        'actionTypes': json.dumps(['skip']),
    })
    url = SPONSORBLOCK_API.format(prefix=prefix) + '?' + query
    try:
        raw = (opener or _default_get)(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # No segments known for this hash prefix.
            return []
        raise
    return parse_segments(json.loads(raw), video_id)


class SegmentSkips(object):
    """Decide SponsorBlock skips for one playing file.

    Each segment skips once. A seek on an adaptive stream resumes at the
    chunk start before the target, which can still lie inside the segment,
    so a segment re-arms only after playback leaves the segment.
    """

    def __init__(self, segments):
        self._segments = segments or []
        self._skipped = set()

    def check(self, position):
        """Return the segment to skip at position (seconds), else None."""
        target = None
        for index, segment in enumerate(self._segments):
            # A small tolerance before the end counts as past the segment.
            if not segment['start'] <= position < segment['end'] - 0.5:
                self._skipped.discard(index)
            elif index not in self._skipped:
                self._skipped.add(index)
                if target is None or segment['end'] > target['end']:
                    target = segment
        return target


# The service samples the position once per second.
MAX_STEP = 3.0


def steady(previous, position):
    """True when position continues playback from the previous sample.

    While a seek or a stall recovery runs, Kodi can report a position far
    from the real one. A jump, a stall or a pause gives no trusted position
    until the next sample continues the playback.
    """
    return (previous is not None and position is not None
            and 0 < position - previous <= MAX_STEP)


def ends_video(segment, total_time):
    """True when segment runs to the end of a video of total_time seconds."""
    return total_time > 0 and segment['end'] >= total_time - 1.0
