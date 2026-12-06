# -*- coding: utf-8 -*-
"""
    YTM4K - local audio stream proxy with next-track prebuffering.

    Kodi plays http://127.0.0.1:<port>/audio/<video id>; the HTTP handler
    calls AudioProxyManager.serve_request, which streams the signed
    googlevideo URL that the resolver returns. The proxy gives Kodi:

    * Byte ranges (RFC 7233) on HEAD and GET, so Kodi can seek.
    * Stable URLs: a signed URL that expired (HTTP 403 or 410) is resolved
      again once, and the request continues without an error.
    * Gapless starts: prebuffer(video_id) loads the first bytes of the next
      track on a background thread. A request that starts inside those
      bytes gets them at once, and the rest streams from upstream.

    Memory stays bounded: at most max_cache_tracks tracks (least recently
    used first out), at most max_cache_bytes total cached audio bytes, and
    SABR prebuffering pauses until active playback signals demand.

    Pure standard-library Python; zero Kodi imports.

    SPDX-License-Identifier: GPL-2.0-only
"""

import collections
import http.client
import math
import re
import struct
import threading
import time
import urllib.error
import urllib.request

import http_pool
import sabr

UPSTREAM_TIMEOUT = 15
CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_CACHE_BYTES = 32 * 1024 * 1024
DEFAULT_TARGET_LOUDNESS = -23.0
DEFAULT_ASSUMED_TRACK_LUFS = -14.0
_WEBM_CLUSTER_ID = b'\x1f\x43\xb6\x75'
_OPUS_HEAD_MAGIC = b'OpusHead'
_OPUS_HEAD_LEN = 19
_OPUS_SCAN_LIMIT = 65536
# googlevideo answers 403 (or 410) when the signed URL expired.
EXPIRED_CODES = (403, 410)

_VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')
_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
_MIME = re.compile(r'%s/%s(?:\s*;[\x20-\x7e]*)?' % (_TOKEN, _TOKEN))
_HEADER_NAME = re.compile(_TOKEN)
_HEADER_VALUE = re.compile(r'[\x20-\x7e\t]*')
_RANGE = re.compile(r'\s*bytes\s*=\s*([0-9]{0,18})\s*-\s*([0-9]{0,18})\s*')
_CONTENT_RANGE = re.compile(r'\s*bytes\s+([0-9]{1,18})-([0-9]{1,18})/([0-9]{1,18})\s*')
# What a failed or closed upstream connection raises.
_READ_ERRORS = (OSError, ValueError, AttributeError, http.client.HTTPException)


class ProxyError(Exception):
    """The upstream stream or the resolver gave no usable answer."""


class _Changed(ProxyError):
    """Upstream sent another file than the cached size describes."""


_FAILURES = (ProxyError,) + _READ_ERRORS


def _default_open(request):
    headers = dict(request.header_items())
    return http_pool.open_stream('GET', request.full_url, headers=headers, timeout=UPSTREAM_TIMEOUT)


def _finite_number(value):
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


def _is_opus_mime(mime):
    low = str(mime or '').lower()
    return 'opus' in low or 'webm' in low


def compute_gain_db(track_lufs, target_lufs=DEFAULT_TARGET_LOUDNESS, enabled=True, max_boost_db=0.0):
    """Compute lossless gain adjustment in dB to match target_lufs without peak clipping."""
    if not enabled:
        return 0.0
    target = _finite_number(target_lufs)
    if target is None or not (-40.0 <= target <= -5.0):
        target = DEFAULT_TARGET_LOUDNESS
    measured = _finite_number(track_lufs)
    if measured is None or not (-60.0 <= measured <= 10.0):
        measured = DEFAULT_ASSUMED_TRACK_LUFS
    gain = target - measured
    gain = max(-40.0, min(float(max_boost_db), gain))
    return round(gain, 2)


def patch_opus_head_gain(buf, gain_db, mime=''):
    """Patch RFC 7845 OpusHead output_gain (Q7.8 dB) in place inside a WebM init segment."""
    if mime and not _is_opus_mime(mime):
        return False
    delta_db = _finite_number(gain_db)
    if delta_db is None or abs(delta_db) < 0.05:
        return False
    limit = min(len(buf), _OPUS_SCAN_LIMIT)
    cluster_pos = buf.find(_WEBM_CLUSTER_ID, 0, limit)
    if cluster_pos >= 0:
        limit = cluster_pos
    start = 0
    while start < limit:
        idx = buf.find(_OPUS_HEAD_MAGIC, start, limit)
        if idx < 0 or idx + _OPUS_HEAD_LEN > limit:
            return False
        ver = buf[idx + 8]
        channels = buf[idx + 9]
        mapping = buf[idx + 18]
        if ver == 1 and 1 <= channels <= 8 and mapping in (0, 1, 255):
            orig_q78 = struct.unpack_from('<h', buf, idx + 16)[0]
            delta_q78 = int(round(delta_db * 256.0))
            new_q78 = max(-32768, min(32767, orig_q78 + delta_q78))
            struct.pack_into('<h', buf, idx + 16, new_q78)
            return True
        start = idx + 1
    return False


def parse_range(header):
    """Parse a single byte range header.

    Return None to serve the whole file (no header, another unit, several
    ranges, or invalid syntax: RFC 7233 lets a server ignore those),
    (start, end or None) for 'bytes=start-[end]', or (None, length) for
    the suffix range 'bytes=-length'.
    """
    match = _RANGE.fullmatch(header) if isinstance(header, str) else None
    if not match or match.groups() == ('', ''):
        return None
    first, last = match.groups()
    if not first:
        return None, int(last)
    start, end = int(first), int(last) if last else None
    if end is not None and end < start:
        return None
    return start, end


def satisfy(spec, size):
    """Return the inclusive (start, end) that a range selects in size bytes, or None for 416."""
    if spec is None:
        return 0, size - 1
    if size <= 0:
        return None
    start, end = spec
    if start is None:
        return (max(0, size - end), size - 1) if end else None
    if start >= size:
        return None
    return start, size - 1 if end is None else min(end, size - 1)


def _validated(info):
    """Check the resolver answer: direct URL or SABR stream descriptor."""
    if not isinstance(info, dict):
        raise ProxyError('resolver gave no stream')
    mime = info.get('mime')
    if not (isinstance(mime, str) and _MIME.fullmatch(mime)):
        raise ProxyError('resolver gave no usable MIME type')
    headers = info.get('headers') or {}
    if not (isinstance(headers, dict) and all(
            isinstance(name, str) and _HEADER_NAME.fullmatch(name)
            and isinstance(value, str) and _HEADER_VALUE.fullmatch(value)
            for name, value in headers.items())):
        raise ProxyError('resolver gave unusable headers')
    duration = info.get('duration') or 0
    if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
        raise ProxyError('resolver gave an unusable duration')

    transport = str(info.get('transport') or 'direct')
    track_lufs = _finite_number(info.get('track_lufs'))
    if track_lufs is not None and not (-60.0 <= track_lufs <= 10.0):
        track_lufs = None
    loudness_db = _finite_number(info.get('loudness_db'))
    if loudness_db is not None and not (-40.0 <= loudness_db <= 40.0):
        loudness_db = None
    gain_db = _finite_number(info.get('gain_db'))
    if gain_db is not None and not (-40.0 <= gain_db <= 20.0):
        gain_db = None
    out = {
        'mime': mime,
        'headers': dict(headers),
        'duration': duration,
        'transport': transport,
        'itag': info.get('itag') or 0,
        'bitrate': info.get('bitrate') or 0,
        'tier': str(info.get('tier') or 'standard'),
        'client': str(info.get('client') or ''),
        'track_lufs': track_lufs,
        'loudness_db': loudness_db,
        'gain_db': gain_db,
    }
    if transport == 'sabr':
        sabr_url = info.get('sabr_url')
        if not (isinstance(sabr_url, str) and sabr_url.startswith(('https://', 'http://'))
                and _HEADER_VALUE.fullmatch(sabr_url) and ' ' not in sabr_url and '\t' not in sabr_url):
            raise ProxyError('resolver gave no usable SABR URL')
        if not info.get('ustreamer_config'):
            raise ProxyError('resolver gave no SABR ustreamer config')
        content_length = info.get('content_length') or 0
        if isinstance(content_length, bool) or not isinstance(content_length, int) or content_length < 0:
            content_length = 0
        out.update({
            'url': sabr_url,
            'sabr_url': sabr_url,
            'ustreamer_config': info.get('ustreamer_config'),
            'last_modified': info.get('last_modified') or 0,
            'xtags': info.get('xtags') or '',
            'content_length': content_length,
            'client_version': info.get('client_version') or '',
            'hl': info.get('hl') or 'en',
            'gl': info.get('gl') or 'US',
        })
        return out

    url = info.get('url')
    if not (isinstance(url, str) and url.startswith(('https://', 'http://'))
            and _HEADER_VALUE.fullmatch(url) and ' ' not in url and '\t' not in url):
        raise ProxyError('resolver gave no usable URL')
    out['url'] = url
    return out


def _status(response):
    status = getattr(response, 'status', None)
    return status if status is not None else response.getcode()


class _Track(object):
    """The cached state of one video: the resolved stream, the size, and one audio buffer."""

    def __init__(self, video_id):
        self.video_id = video_id
        self.lock = threading.Lock()  # one resolver call at a time
        self.info = None
        self.resolved_at = 0.0
        self.size = None
        self.head = None
        self.ready = threading.Event()  # clear while a prebuffer runs
        self.ready.set()
        self.cancel = threading.Event()
        self.worker = None
        self.sabr_cond = threading.Condition()
        self.sabr_demand = threading.Event()
        self.sabr_buf = None
        self.sabr_started = False
        self.sabr_done = False
        self.sabr_error = None
        self.sabr_worker = None
        self.readers = 0  # open Kodi requests; guarded by AudioProxyManager._lock


class AudioProxyManager(object):
    """Serve audio streams to Kodi from resolved, prebuffered upstream URLs."""

    def __init__(self, resolver, prebuffer_bytes=512 * 1024, max_cache_tracks=3, url_ttl=1800,
                 upstream_opener=None, clock=time.monotonic, fallback_resolver=None,
                 sabr_fetcher=None, on_stream_resolved=None,
                 max_cache_bytes=DEFAULT_MAX_CACHE_BYTES, sabr_prebuffer_bytes=None,
                 gain_calculator=None):
        self._resolver = resolver
        self._fallback_resolver = fallback_resolver
        self._sabr_fetcher = sabr_fetcher or sabr.fetch_sabr_audio
        self._on_stream_resolved = on_stream_resolved
        self._gain_calculator = gain_calculator
        self.prebuffer_bytes = max(0, int(prebuffer_bytes))
        if sabr_prebuffer_bytes is not None:
            self.sabr_prebuffer_bytes = max(0, int(sabr_prebuffer_bytes))
        else:
            self.sabr_prebuffer_bytes = min(self.prebuffer_bytes, 1024 * 1024)
        self.max_cache_tracks = max(1, int(max_cache_tracks))
        self.max_cache_bytes = max(0, int(max_cache_bytes))
        self.url_ttl = url_ttl
        self._opener = upstream_opener or _default_open
        self._clock = clock
        self._lock = threading.Lock()
        self._tracks = collections.OrderedDict()
        self._responses = {}  # open upstream response -> owning track (prebuffer) or None
        self._closed = threading.Event()
        self._playing_id = None  # video of the latest Kodi GET; guarded by _lock

    # Cache

    def _track(self, video_id, reader=False, playing=False):
        """Return the cached track; reader=True counts one open Kodi request until _leave()."""
        with self._lock:
            if self._closed.is_set():
                raise ProxyError('proxy closed')
            track = self._tracks.get(video_id)
            if track is None:
                track = self._tracks[video_id] = _Track(video_id)
            self._tracks.move_to_end(video_id)
            if reader:
                track.readers += 1
            if playing:
                self._playing_id = video_id
            evicted = []
            for vid in list(self._tracks.keys()):
                if len(self._tracks) <= self.max_cache_tracks:
                    break
                if self._evictable(self._tracks[vid], keep_video_id=video_id):
                    evicted.append(self._tracks.pop(vid))
        if evicted:
            self._abort(evicted)
        return track

    def _leave(self, track):
        with self._lock:
            track.readers -= 1

    def _evictable(self, track, keep_video_id=None):
        """Return False for a track that Kodi reads or plays now; call with _lock held."""
        return (track.readers == 0 and track.video_id != keep_video_id
                and track.video_id != self._playing_id)

    def _abort(self, tracks):
        """Stop the prebuffer and SABR downloads of tracks that left the cache."""
        for track in tracks:
            track.cancel.set()
            track.sabr_demand.set()
            with track.sabr_cond:
                track.sabr_cond.notify_all()
        with self._lock:
            responses = [response for response, owner in self._responses.items()
                         if owner is not None and owner.cancel.is_set()]
        for response in responses:
            self._release(response)

    def _track_bytes(self, track):
        """Return buffered byte count for one track without double counting."""
        with track.sabr_cond:
            if track.head is not None:
                return len(track.head)
            if track.sabr_buf is not None:
                return len(track.sabr_buf)
            return 0

    def cached_bytes(self):
        """The number of prebuffered and active SABR audio bytes held in memory."""
        with self._lock:
            tracks = list(self._tracks.values())
        return sum(self._track_bytes(track) for track in tracks)

    def _enforce_budget(self, keep_video_id=None):
        """Evict oldest LRU tracks while total cached audio bytes exceed max_cache_bytes."""
        if not self.max_cache_bytes:
            return
        while self.cached_bytes() > self.max_cache_bytes:
            evicted = None
            with self._lock:
                for vid, track in list(self._tracks.items()):
                    if self._evictable(track, keep_video_id):
                        evicted = self._tracks.pop(vid)
                        break
            if evicted is None:
                break
            self._abort([evicted])

    def invalidate(self, video_id=None):
        """Forget one video (or all): the resolved URL, the size, and the head bytes.

        Prebuffer downloads of the forgotten videos stop; requests that
        already stream keep playing.
        """
        with self._lock:
            if video_id is None:
                tracks = list(self._tracks.values())
                self._tracks.clear()
            else:
                track = self._tracks.pop(video_id, None)
                tracks = [track] if track else []
        self._abort(tracks)

    def close(self, timeout=5.0):
        """Stop every upstream download and wait for the prebuffer threads."""
        self._closed.set()
        with self._lock:
            tracks = list(self._tracks.values())
            self._tracks.clear()
            responses = list(self._responses)
        for track in tracks:
            track.cancel.set()
            track.sabr_demand.set()
            with track.sabr_cond:
                track.sabr_cond.notify_all()
        for response in responses:
            self._release(response)
        deadline = time.monotonic() + timeout
        for track in tracks:
            if track.worker is not None:
                track.worker.join(max(0.0, deadline - time.monotonic()))
            if track.sabr_worker is not None:
                track.sabr_worker.join(max(0.0, deadline - time.monotonic()))

    # Upstream

    def _notify_resolved(self, video_id, info):
        if self._on_stream_resolved is not None:
            try:
                self._on_stream_resolved(video_id, info)
            except Exception:
                pass

    def _apply_gain_info(self, info):
        if self._gain_calculator is not None:
            try:
                computed = _finite_number(self._gain_calculator(info))
            except Exception:
                computed = None
            info['gain_db'] = computed if computed is not None else 0.0
        elif info.get('gain_db') is None:
            info['gain_db'] = 0.0
        return info

    def _resolve(self, track, stale_url=None, use_fallback=False):
        """The stream of track; resolve again when the URL is old or stale_url failed."""
        with track.lock:
            info = track.info
            if (not use_fallback and info is not None
                    and self._clock() - track.resolved_at < self.url_ttl
                    and info['url'] != stale_url):
                return info
            fn = self._fallback_resolver if (use_fallback and self._fallback_resolver is not None) else self._resolver
            try:
                answer = fn(track.video_id)
            except Exception as exc:  # The resolver is a plug-in boundary.
                raise ProxyError('resolver failed: %s' % exc) from exc
            fresh = self._apply_gain_info(_validated(answer))
            with self._lock:
                if info is not None and (fresh['mime'] != info['mime'] or fresh['transport'] != info['transport']):
                    track.size, track.head = None, None
                track.info, track.resolved_at = fresh, self._clock()
            if fresh['transport'] != 'sabr':
                self._notify_resolved(track.video_id, fresh)
            return fresh

    def _fallback_from_sabr(self, track, exc):
        if self._fallback_resolver is None:
            raise ProxyError('SABR failed: %s' % exc) from exc
        fallback_raw = self._fallback_resolver(track.video_id)
        fallback = self._apply_gain_info(_validated(fallback_raw))
        with self._lock:
            track.info, track.resolved_at = fallback, self._clock()
            track.size, track.head = None, None
        self._notify_resolved(track.video_id, fallback)
        return False

    def _run_sabr_producer(self, track, info, pause_after_bytes=0):
        gain_db = _finite_number(info.get('gain_db')) or 0.0
        want_patch = bool(abs(gain_db) >= 0.05 and _is_opus_mime(info.get('mime')))
        patched = not want_patch

        def _on_chunk(chunk):
            nonlocal patched
            if not chunk:
                return
            with track.sabr_cond:
                if track.sabr_buf is None:
                    return
                track.sabr_buf.extend(chunk)
                if not patched:
                    if (
                        patch_opus_head_gain(track.sabr_buf, gain_db, info.get('mime'))
                        or len(track.sabr_buf) >= _OPUS_SCAN_LIMIT
                        or _WEBM_CLUSTER_ID in track.sabr_buf
                    ):
                        patched = True
                cur_len = len(track.sabr_buf)
                track.sabr_cond.notify_all()
                # Prebuffer pauses once the initial window fills until playback demands more.
                while (
                    pause_after_bytes > 0
                    and cur_len >= pause_after_bytes
                    and not track.sabr_demand.is_set()
                    and not track.cancel.is_set()
                    and not self._closed.is_set()
                ):
                    track.sabr_cond.wait(timeout=0.5)
            self._enforce_budget(keep_video_id=track.video_id)

        audio_bytes = b''
        try:
            try:
                audio_bytes = self._sabr_fetcher(info, cancel_event=track.cancel, on_chunk=_on_chunk)
            except TypeError:
                audio_bytes = self._sabr_fetcher(info, cancel_event=track.cancel)
                if audio_bytes:
                    with track.sabr_cond:
                        if track.sabr_buf is not None and not track.sabr_buf:
                            track.sabr_buf.extend(audio_bytes)
                            if not patched:
                                patch_opus_head_gain(track.sabr_buf, gain_db, info.get('mime'))
                                patched = True
                            track.sabr_cond.notify_all()
        except Exception as exc:
            with track.sabr_cond:
                # Keep sabr_buf: an active Kodi reader drains the downloaded bytes before the stream ends.
                track.sabr_error = exc
                track.sabr_done = True
                track.sabr_cond.notify_all()
            return

        # Transfer the single bytearray directly to track.head with zero full-track copy.
        finalized = False
        with track.sabr_cond:
            buf = track.sabr_buf
            if (buf is None or len(buf) == 0) and audio_bytes:
                buf = audio_bytes if isinstance(audio_bytes, bytearray) else bytearray(audio_bytes)
            if buf is not None and not patched:
                patch_opus_head_gain(buf, gain_db, info.get('mime'))
                patched = True
            track.sabr_buf = None
            track.sabr_done = True
            if not track.cancel.is_set() and not self._closed.is_set() and buf:
                with self._lock:
                    track.head = buf
                    track.size = len(buf)
                finalized = True
            track.sabr_cond.notify_all()
        if finalized:
            self._enforce_budget(keep_video_id=track.video_id)
            self._notify_resolved(track.video_id, info)

    def _ensure_sabr_ready(self, track, demand=True):
        """Prepare a SABR track; stream progressively when content_length is known."""
        if demand:
            track.sabr_demand.set()
            with track.sabr_cond:
                track.sabr_cond.notify_all()
        with self._lock:
            if track.head is not None and track.size is not None and len(track.head) == track.size:
                return 'cached'
        info = self._resolve(track)
        if info['transport'] != 'sabr':
            return 'direct'

        content_length = int(info.get('content_length') or 0)
        if content_length <= 0:
            if not demand:
                return 'streaming'
            loaded = self._ensure_sabr_loaded(track)
            return 'cached' if loaded else 'direct'

        pause_limit = self.sabr_prebuffer_bytes if self.sabr_prebuffer_bytes > 0 else 0
        with track.sabr_cond:
            if not track.sabr_started:
                track.sabr_started = True
                track.sabr_buf = bytearray()
                track.sabr_done = False
                track.sabr_error = None
                worker = threading.Thread(
                    target=self._run_sabr_producer,
                    args=(track, info, pause_limit),
                    name='ytm4k-sabr-%s' % track.video_id,
                    daemon=True,
                )
                track.sabr_worker = worker
                worker.start()

            while (
                (track.sabr_buf is None or len(track.sabr_buf) == 0)
                and track.head is None
                and not track.sabr_done
                and not track.cancel.is_set()
                and not self._closed.is_set()
            ):
                track.sabr_cond.wait(timeout=0.5)

            has_bytes = bool((track.sabr_buf is not None and len(track.sabr_buf) > 0) or track.head)
            err = track.sabr_error
            failed = track.sabr_done and (err is not None or not has_bytes)
            stopped = track.cancel.is_set() or self._closed.is_set()
            if failed:
                # Drop the failed download; a draining reader holds a separate reference to the bytes.
                track.sabr_started = False
                track.sabr_buf = None

        if stopped:
            raise ProxyError('download stopped')
        if failed:
            self._fallback_from_sabr(track, err or sabr.SabrError('SABR returned no data'))
            return 'direct'

        with self._lock:
            if track.head is not None and track.size is not None and len(track.head) == track.size:
                return 'cached'
            if track.size is None:
                track.size = content_length
        return 'streaming'

    def _ensure_sabr_loaded(self, track):
        """Fetch complete SABR audio bytes into track.head/track.size; fall back on error."""
        with self._lock:
            if track.head is not None and track.size is not None and len(track.head) == track.size:
                return True
        info = self._resolve(track)
        if info['transport'] != 'sabr':
            return False
        with track.lock:
            with self._lock:
                if track.head is not None and track.size is not None and len(track.head) == track.size:
                    return True
            try:
                audio_bytes = self._sabr_fetcher(info, cancel_event=track.cancel)
            except Exception as exc:
                return self._fallback_from_sabr(track, exc)
            buf = audio_bytes if isinstance(audio_bytes, bytearray) else bytearray(audio_bytes)
            gain_db = _finite_number(info.get('gain_db')) or 0.0
            if abs(gain_db) >= 0.05:
                patch_opus_head_gain(buf, gain_db, info.get('mime'))
            with self._lock:
                if track.cancel.is_set() or self._closed.is_set():
                    raise ProxyError('download stopped')
                track.head = buf
                track.size = len(buf)
            self._enforce_budget(keep_video_id=track.video_id)
            self._notify_resolved(track.video_id, info)
            return True

    def _register(self, response, owner):
        """Track an open response so close() and invalidate() can stop the download."""
        with self._lock:
            stopped = self._closed.is_set() or (owner is not None and owner.cancel.is_set())
            if not stopped:
                self._responses[response] = owner
        if stopped:
            self._release(response)
            raise ProxyError('download stopped')

    def _release(self, response):
        with self._lock:
            self._responses.pop(response, None)
        try:
            response.close()
        except _READ_ERRORS:
            pass

    def _open(self, track, start, end, owner=None):
        """Open upstream bytes start..end (end None: to the end of the file).

        Return (response, total) with the response at byte start. An
        expired signed URL is resolved again once.
        """
        stale_url = None
        for attempt in range(2):
            info = self._resolve(track, stale_url)
            headers = dict(info['headers'])
            headers['Range'] = 'bytes=%d-%s' % (start, '' if end is None else end)
            try:
                response = self._opener(urllib.request.Request(info['url'], headers=headers))
                break
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code not in EXPIRED_CODES or attempt:
                    raise
                stale_url = info['url']
        self._register(response, owner)
        try:
            total = self._span(response, start)
            with self._lock:
                if track.size is None:
                    track.size = total
                elif track.size != total:
                    # Another file than the cached head and size describe.
                    track.size, track.head = total, None
                    raise _Changed('upstream file changed')
        except BaseException:
            self._release(response)
            raise
        return response, total

    @staticmethod
    def _span(response, start):
        """The total size of the file; a 200 answer is read up to byte start."""
        status = _status(response)
        if status == 206:
            match = _CONTENT_RANGE.fullmatch(response.headers.get('Content-Range') or '')
            if not match:
                raise ProxyError('upstream sent no usable Content-Range')
            first, last, total = (int(group) for group in match.groups())
            if first != start or not first <= last < total:
                raise ProxyError('upstream sent another range')
            return total
        if status == 200:
            # The server ignored the range: skip to start in the whole file.
            length = response.headers.get('Content-Length') or ''
            if not (length.isascii() and length.isdigit()) or start >= int(length):
                raise ProxyError('upstream sent no usable Content-Length')
            total, skipped = int(length), 0
            while skipped < start:
                chunk = response.read(min(CHUNK_BYTES, start - skipped))
                if not chunk:
                    raise ProxyError('upstream ended early')
                skipped += len(chunk)
            return total
        raise ProxyError('upstream answered HTTP %s' % status)

    def _size(self, track):
        response, total = self._open(track, 0, 0)
        self._release(response)
        return total

    # Prebuffer

    def prebuffer(self, video_id):
        """Load the first prebuffer_bytes of video_id on a background thread.

        Return an Event that is set when the head bytes are ready (or the
        load failed), or None when prebuffering is off or the ID is bad.
        """
        if not self.prebuffer_bytes or not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
            return None
        try:
            track = self._track(video_id)
        except ProxyError:
            return None
        with self._lock:
            if self._closed.is_set():
                return None
            if track.head is not None or not track.ready.is_set():
                return track.ready
            track.ready.clear()
            # Start under the lock so close() never joins a thread that has not started.
            track.worker = threading.Thread(target=self._prebuffer, args=(track,),
                                            name='ytm4k-prebuffer-%s' % video_id, daemon=True)
            track.worker.start()
        return track.ready

    def _prebuffer(self, track):
        response = None
        try:
            info = self._resolve(track)
            if info['transport'] == 'sabr':
                if self._ensure_sabr_ready(track, demand=False) in ('cached', 'streaming'):
                    return
            response, total = self._open(track, 0, self.prebuffer_bytes - 1, owner=track)
            wanted = min(total, self.prebuffer_bytes)
            chunks, received = [], 0
            while received < wanted and not track.cancel.is_set():
                try:
                    chunk = response.read(min(CHUNK_BYTES, wanted - received))
                except _READ_ERRORS:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                received += len(chunk)
            # Any bytes from the start serve a request; a short head is still a head.
            head_buf = None
            if chunks and not track.cancel.is_set():
                head_buf = bytearray(b''.join(chunks))
                gain_db = _finite_number(info.get('gain_db')) or 0.0
                if abs(gain_db) >= 0.05:
                    patch_opus_head_gain(head_buf, gain_db, info.get('mime'))
            with self._lock:
                if head_buf is not None and not track.cancel.is_set():
                    track.head = head_buf
            self._enforce_budget(keep_video_id=track.video_id)
        except _FAILURES:
            pass  # Only an optimization: the request itself opens upstream.
        finally:
            if response is not None:
                self._release(response)
            track.ready.set()

    # Requests

    def serve_request(self, handler, video_id):
        """Answer the GET or HEAD request of a BaseHTTPRequestHandler for video_id."""
        if handler.command not in ('GET', 'HEAD'):
            handler.send_response(405)
            handler.send_header('Allow', 'GET, HEAD')
            handler.send_header('Content-Length', '0')
            handler.end_headers()
            return
        if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
            handler.send_error(404)
            return
        is_get = handler.command == 'GET'
        try:
            track = self._track(video_id, reader=True, playing=is_get)
        except ProxyError:
            handler.send_error(503)
            return
        try:
            if is_get:
                track.sabr_demand.set()
                with track.sabr_cond:
                    track.sabr_cond.notify_all()
            track.ready.wait(UPSTREAM_TIMEOUT)  # Let a running prebuffer finish first.
            spec = parse_range(handler.headers.get('Range'))
            try:
                self._serve(handler, track, spec)
            except OSError:
                handler.close_connection = True  # Kodi closed the connection.
        finally:
            self._leave(track)

    def _serve(self, handler, track, spec):
        for attempt in range(2):
            try:
                plan = self._plan(handler.command, track, spec)
                break
            except _Changed:
                if attempt:
                    handler.send_error(502)
                    return
            except _FAILURES:
                handler.send_error(502)
                return
        if plan[0] == 416:
            self._send_unsatisfiable(handler, plan[1])
            return
        start, end, size, head, response = plan
        self._send_headers(handler, track, spec is not None, start, end, size)
        if handler.command == 'HEAD':
            return
        try:
            if response == 'sabr_stream':
                self._copy_sabr_stream(handler, track, start, end)
                return
            if response is None:
                head_end = min(end + 1, len(head))
                pos = start
                mv = memoryview(head)
                try:
                    while pos < head_end:
                        stop = min(head_end, pos + CHUNK_BYTES)
                        handler.wfile.write(mv[pos:stop].tobytes())
                        pos = stop
                finally:
                    mv.release()
                start = len(head)
            self._copy(handler, track, start, end, response)
        except ProxyError:
            handler.close_connection = True  # The headers are out: end the body short.

    def _copy_sabr_stream(self, handler, track, start, end):
        """Stream bytes progressively from track SABR buffer as chunks arrive."""
        track.sabr_demand.set()
        with track.sabr_cond:
            track.sabr_cond.notify_all()
        offset = start
        buf = None
        while offset <= end:
            with track.sabr_cond:
                while True:
                    # Hold a separate reference: a failed download drops track.sabr_buf, and this reader drains the bytes.
                    current = track.sabr_buf if track.sabr_buf is not None else track.head
                    if current is not None:
                        buf = current
                    avail = len(buf) if buf is not None else 0
                    if offset < avail or track.sabr_done or track.cancel.is_set() or self._closed.is_set():
                        break
                    track.sabr_cond.wait(timeout=0.5)
                if self._closed.is_set() or track.cancel.is_set():
                    raise ProxyError('download stopped')
                if offset < avail:
                    stop = min(avail, offset + CHUNK_BYTES, end + 1)
                    mv = memoryview(buf)
                    try:
                        chunk = mv[offset:stop].tobytes()
                    finally:
                        mv.release()
                else:
                    chunk = b''
            if not chunk:
                raise ProxyError('SABR stream ended at byte %d' % offset)
            handler.wfile.write(chunk)
            offset += len(chunk)

    def _plan(self, method, track, spec):
        """Return (416, size), or (start, end, size, head, response) for the answer.

        response is the open upstream answer at start, 'sabr_stream' for an
        in-flight progressive SABR buffer, or None when the head bytes cover
        start (or for HEAD).
        """
        with self._lock:
            size, head, info = track.size, track.head, track.info
        sabr_state = ''
        if info is None or info.get('transport') == 'sabr':
            resolved = self._resolve(track)
            if resolved.get('transport') == 'sabr':
                sabr_state = self._ensure_sabr_ready(track, demand=(method == 'GET'))
                with self._lock:
                    size, head = track.size, track.head
        if size is None and method == 'HEAD' and sabr_state == 'streaming':
            # The SABR length stays unknown until the download completes, and sabr_url takes no ranged GET.
            return 0, None, None, None, None
        if size is None and (method == 'HEAD' or (spec and spec[0] is None)):
            size = self._size(track)
        if size is not None:
            span = satisfy(spec, size)
            if span is None:
                return 416, size
            start, end = span
        else:
            start, end = spec or (0, None)
        if method == 'HEAD' or (head and start < len(head)):
            return start, end, size, head, None
        if sabr_state == 'streaming':
            return start, end, size, None, 'sabr_stream'
        try:
            response, size = self._open(track, start, end)
        except urllib.error.HTTPError as exc:
            if exc.code != 416:
                raise
            return 416, self._size(track)
        return start, size - 1 if end is None else min(end, size - 1), size, head, response

    @staticmethod
    def _send_unsatisfiable(handler, size):
        handler.send_response(416)
        handler.send_header('Content-Range', 'bytes */%d' % size)
        handler.send_header('Content-Length', '0')
        handler.end_headers()

    @staticmethod
    def _send_headers(handler, track, partial, start, end, size):
        if size is None:
            # HEAD of a SABR stream with an unknown length: no Content-Length or Content-Range.
            handler.send_response(200)
            handler.send_header('Content-Type', track.info['mime'])
            handler.send_header('Accept-Ranges', 'bytes')
            handler.end_headers()
            return
        handler.send_response(206 if partial else 200)
        handler.send_header('Content-Type', track.info['mime'])
        handler.send_header('Accept-Ranges', 'bytes')
        handler.send_header('Content-Length', str(end - start + 1))
        if partial:
            handler.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        handler.end_headers()

    def _copy(self, handler, track, start, end, response=None):
        """Write upstream bytes start..end; reopen at the offset after a short or dropped answer."""
        offset = start
        info = track.info or {}
        gain_db = _finite_number(info.get('gain_db')) or 0.0
        need_head_patch = bool(offset == 0 and abs(gain_db) >= 0.05 and _is_opus_mime(info.get('mime')))
        head_pending = bytearray() if need_head_patch else None
        while offset <= end:
            if self._closed.is_set():
                raise ProxyError('proxy closed')
            if response is None:
                try:
                    response = self._open(track, offset, end)[0]
                except _FAILURES as exc:
                    raise ProxyError('upstream failed at byte %d' % offset) from exc
            progressed = False
            try:
                while offset <= end:
                    try:
                        chunk = response.read(min(CHUNK_BYTES, end - offset + 1))
                    except _READ_ERRORS:
                        break
                    if not chunk:
                        break
                    if head_pending is not None:
                        head_pending.extend(chunk)
                        offset += len(chunk)
                        progressed = True
                        if (
                            patch_opus_head_gain(head_pending, gain_db, info.get('mime'))
                            or len(head_pending) >= _OPUS_SCAN_LIMIT
                            or _WEBM_CLUSTER_ID in head_pending
                            or offset > end
                        ):
                            handler.wfile.write(bytes(head_pending))
                            head_pending = None
                        continue
                    handler.wfile.write(chunk)
                    offset += len(chunk)
                    progressed = True
            finally:
                self._release(response)
                response = None
            if head_pending is not None and (offset > end or not progressed):
                patch_opus_head_gain(head_pending, gain_db, info.get('mime'))
                handler.wfile.write(bytes(head_pending))
                head_pending = None
            if not progressed:
                raise ProxyError('upstream sent no bytes')
