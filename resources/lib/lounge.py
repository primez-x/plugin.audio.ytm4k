# -*- coding: utf-8 -*-
"""
    YTM4K - YouTube Lounge screen receiver ("Watch on TV" / "Link with TV code").

    Implements the screen side of YouTube's Lounge protocol:
    - Generates/persists a screen_id and fetches a lounge_token
    - Requests a 12-digit TV pairing code for mobile YouTube app pairing
    - Maintains a long-poll bc/bind session to receive remote commands
      (setPlaylist, addVideo, insertVideo, removeVideo, play, pause,
      seekTo, setVolume, next, previous, getNowPlaying, getVolume)
    - Tracks connected remotes from loungeStatus and reports playback state
      back to them

    One receiver serves one client theme. The Lounge server disconnects a
    remote whose theme differs from the screen theme ("unmatchingTheme"), so
    the YouTube app ('cl') and the YouTube Music app ('m') each need a screen.

    Pure Python 3 standard library; HTTP openers are injectable for offline tests.

    SPDX-License-Identifier: GPL-2.0-only
"""

import http.client
import json
import random
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from models import valid_video_id


LOUNGE_BASE = 'https://www.youtube.com/api/lounge'
GENERATE_SCREEN_ID_URL = LOUNGE_BASE + '/pairing/generate_screen_id'
LOUNGE_TOKEN_URL = LOUNGE_BASE + '/pairing/get_lounge_token_batch'
PAIRING_CODE_URL = LOUNGE_BASE + '/pairing/get_pairing_code?ctx=pair'
REGISTER_PAIRING_URL = LOUNGE_BASE + '/pairing/register_pairing_code'
BIND_URL = LOUNGE_BASE + '/bc/bind'
DEFAULT_APP = 'ytm4k-kodi-v1'
USER_AGENT = 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version'

THEME_YOUTUBE = 'cl'
THEME_MUSIC = 'm'
THEMES = (THEME_YOUTUBE, THEME_MUSIC)

# Lounge player states reported in nowPlaying / onStateChange.
STATE_IDLE = -1
STATE_PLAYING = 1
STATE_PAUSED = 2
STATE_LOADING = 3
STATE_STOPPED = 4

# A cast request that Kodi has not started within this time no longer
# overrides the reported Kodi state.
CAST_LOAD_TIMEOUT = 45.0
# Seconds to hold back volume reports while a remote adjusts volume.
REMOTE_VOLUME_HOLD = 1.0
# Coalescing windows for outbound onVolumeChanged events.
REMOTE_VOLUME_DEBOUNCE = 0.5
LOCAL_VOLUME_DEBOUNCE = 0.2

# Screen identity reported to remotes in loungeStatus.
DEVICE_INFO = json.dumps({
    'brand': 'YTM4K',
    'model': 'Kodi',
    'year': 0,
    'os': 'Linux',
    'osVersion': '',
    'chipset': '',
    'clientName': 'TVHTML5',
    'mdxDialServerType': 'MDX_DIAL_SERVER_TYPE_UNKNOWN',
}, separators=(',', ':'))


def format_pairing_code(raw_code):
    """Format a 12-digit pairing code as 'XXX XXX XXX XXX'."""
    digits = ''.join(ch for ch in str(raw_code or '') if ch.isdigit())
    if len(digits) == 12:
        return '%s %s %s %s' % (digits[0:3], digits[3:6], digits[6:9], digits[9:12])
    return str(raw_code or '').strip()


def parse_bind_chunks(raw_text):
    """Parse YouTube Lounge length-prefixed JSON chunk frames.

    YouTube's bc/bind response consists of repeating:
        <byte_or_char_len>\n
        <json_array>
    Returns a flat list of event tuples (seq_id, event_name, payload_list).
    """
    if isinstance(raw_text, bytes):
        raw_text = raw_text.decode('utf-8', errors='replace')
    events = []
    idx = 0
    length = len(raw_text)
    while idx < length:
        while idx < length and raw_text[idx] in ' \t\r\n':
            idx += 1
        if idx >= length:
            break
        nl = raw_text.find('\n', idx)
        if nl == -1:
            break
        size_token = raw_text[idx:nl].strip()
        if not size_token.isdigit():
            # Try scanning forward for the start of a JSON array
            bracket = raw_text.find('[', idx)
            if bracket == -1:
                break
            decoder = json.JSONDecoder()
            try:
                chunk_obj, end_pos = decoder.raw_decode(raw_text, bracket)
            except ValueError:
                break
            idx = end_pos
        else:
            chunk_len = int(size_token)
            body_start = nl + 1
            body_end = body_start + chunk_len
            segment = raw_text[body_start:body_end]
            idx = body_end
            try:
                chunk_obj = json.loads(segment)
            except ValueError:
                # Fallback to raw_decode if chunk_len was bytes vs chars
                decoder = json.JSONDecoder()
                try:
                    chunk_obj, end_pos = decoder.raw_decode(raw_text, body_start)
                    idx = end_pos
                except ValueError:
                    continue
        if isinstance(chunk_obj, list):
            for entry in chunk_obj:
                if isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], list) and entry[1]:
                    seq_id = entry[0]
                    ev_name = entry[1][0]
                    ev_args = entry[1][1:]
                    events.append((seq_id, ev_name, ev_args))
    return events


def _default_open(url, data=None, headers=None, timeout=30):
    req_headers = {'User-Agent': USER_AGENT}
    if headers:
        req_headers.update(headers)
    method = 'POST' if data is not None else 'GET'
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def _default_request(url, data=None, headers=None, timeout=30):
    with _default_open(url, data=data, headers=headers, timeout=timeout) as resp:
        return resp.read()


class _KeepAlivePoster(object):
    """Persistent HTTP/1.1 keep-alive POST client for serialized Lounge events."""

    def __init__(self, timeout=10, stop_event=None):
        self._timeout = timeout
        self._stop = stop_event
        self._conn_lock = threading.Lock()
        self._conn = None
        self._target = None

    def _is_stopped(self):
        return self._stop is not None and self._stop.is_set()

    def close(self):
        with self._conn_lock:
            conn = self._conn
            self._conn = None
            self._target = None
        if conn is not None:
            sock_obj = getattr(conn, 'sock', None)
            if sock_obj is not None:
                try:
                    sock_obj.shutdown(2)
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    def _connect(self, scheme, host, port, timeout):
        target = (scheme, host, port)
        with self._conn_lock:
            if self._is_stopped():
                raise OSError('Poster stopped')
            if self._conn is not None and self._target == target:
                return self._conn
            old_conn = self._conn
            if scheme == 'https':
                conn = http.client.HTTPSConnection(host, port or 443, timeout=timeout)
            else:
                conn = http.client.HTTPConnection(host, port or 80, timeout=timeout)
            self._conn = conn
            self._target = target
        if old_conn is not None:
            try:
                old_conn.close()
            except Exception:
                pass
        return conn

    def post(self, url, data, headers=None, timeout=None):
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme or 'https'
        host = parts.hostname
        port = parts.port
        path = parts.path or '/'
        if parts.query:
            path = path + '?' + parts.query
        req_headers = {'User-Agent': USER_AGENT, 'Connection': 'keep-alive'}
        if headers:
            req_headers.update(headers)
        effective_timeout = self._timeout if timeout is None else timeout

        for attempt in range(2):
            if self._is_stopped():
                raise OSError('Poster stopped')
            conn = self._connect(scheme, host, port, effective_timeout)
            try:
                conn.request('POST', path, body=data, headers=req_headers)
                resp = conn.getresponse()
                body = resp.read()
                if resp.status >= 400:
                    self.close()
                    raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, None)
                return body
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                BrokenPipeError,
                ConnectionResetError,
            ):
                self.close()
                if attempt == 1 or self._is_stopped():
                    raise
            except urllib.error.HTTPError:
                raise
            except Exception:
                self.close()
                raise


def _parse_bool_arg(value):
    if isinstance(value, str):
        return value.strip().lower() == 'true'
    return bool(value)


class LoungeReceiver(object):
    """YouTube Lounge receiver session running in a background thread."""

    def __init__(self, store, theme=THEME_YOUTUBE, screen_name='Kodi YTM4K', on_command=None,
                 get_state=None, get_volume=None, http_request=None, http_stream=None, log=None, clock=None):
        if theme not in THEMES:
            raise ValueError('Unknown Lounge theme: %s' % theme)
        self.store = store
        self.theme = theme
        # The YouTube screen keeps the original keys so existing TV-code links survive.
        self._kv_suffix = '' if theme == THEME_YOUTUBE else '_' + theme
        self.screen_name = str(screen_name or 'Kodi YTM4K')
        self._on_command = on_command or (lambda name, data: None)
        self._get_state = get_state or (lambda: {})
        self._get_volume = get_volume
        self._http = http_request or _default_request
        self._http_stream = http_stream or (None if http_request else _default_open)
        self._log = log or (lambda msg: None)
        self._clock = clock or time.monotonic

        self._lock = threading.Lock()
        self._tx_cond = threading.Condition(self._lock)
        self._send_lock = threading.RLock()
        self._stop = threading.Event()
        self._poster = None if http_request else _KeepAlivePoster(timeout=10, stop_event=self._stop)
        self._thread = None
        self._tx_thread = None
        self._active_stream = None

        self.screen_id = ''
        self.lounge_token = ''
        self.lounge_token_exp = 0.0
        self.sid = ''
        self.gsessionid = ''
        self.last_aid = None
        self.ofs = 0
        self.rid = 1
        self.connected = False
        self.pairing_code = ''
        self.pairing_code_exp = 0.0
        self.device_id = self._ensure_device_id()
        self.senders = {}
        self._cast = {}
        self._cpn = ('', '')
        # Last navigation and volume values sent, so remotes only get changes.
        self._sent_nav = None
        self._sent_volume = None
        # Coalesced outbound report and volume deadlines protected by _tx_cond.
        self._pending_report = False
        self._pending_volume_at = None
        self._pending_force_volume = False
        self._remote_volume_until = 0.0

    def _ensure_device_id(self):
        key = 'lounge_device_id' + self._kv_suffix
        saved = self.store.get_kv(key)
        if saved:
            return str(saved)
        device_id = str(uuid.uuid4())
        self.store.set_kv(key, device_id)
        return device_id

    @property
    def has_senders(self):
        """True while at least one remote is connected to this screen."""
        return self.connected and bool(self.senders)

    def ensure_screen_id(self):
        key = 'lounge_screen_id' + self._kv_suffix
        saved = self.store.get_kv(key)
        if saved:
            self.screen_id = str(saved)
            return self.screen_id
        raw = self._http(GENERATE_SCREEN_ID_URL, data=None, headers=None, timeout=15)
        sid = raw.decode('utf-8', errors='replace').strip()
        if not sid:
            raise RuntimeError('Empty screen_id from Lounge API')
        self.screen_id = sid
        self.store.set_kv(key, sid)
        return sid

    def refresh_lounge_token(self, now=None):
        ts = time.time() if now is None else now
        if self.lounge_token and ts < self.lounge_token_exp - 60:
            return self.lounge_token
        screen_id = self.ensure_screen_id()
        form = urllib.parse.urlencode({'screen_ids': screen_id}).encode('utf-8')
        raw = self._http(
            LOUNGE_TOKEN_URL,
            data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=15,
        )
        data = json.loads(raw.decode('utf-8'))
        screens = data.get('screens') or []
        if not screens or not screens[0].get('loungeToken'):
            raise RuntimeError('No loungeToken returned for screen_id')
        self.lounge_token = screens[0]['loungeToken']
        # Tokens typically last several hours; refresh conservatively at 4 hours
        exp_ms = screens[0].get('expiration')
        if isinstance(exp_ms, (int, float)) and exp_ms > ts * 1000:
            self.lounge_token_exp = exp_ms / 1000.0
        else:
            self.lounge_token_exp = ts + 4 * 3600
        return self.lounge_token

    def get_pairing_code(self, force=False, now=None):
        """Request a fresh 12-digit TV pairing code for Settings -> Watch on TV."""
        ts = time.time() if now is None else now
        if not force and self.pairing_code and ts < self.pairing_code_exp:
            return format_pairing_code(self.pairing_code)
        token = self.refresh_lounge_token(now=ts)
        form = urllib.parse.urlencode({
            'access_type': 'permanent',
            'app': DEFAULT_APP,
            'lounge_token': token,
            'screen_id': self.screen_id,
            'screen_name': self.screen_name,
            'device_id': self.device_id,
        }).encode('utf-8')
        raw = self._http(
            PAIRING_CODE_URL,
            data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=15,
        )
        code = raw.decode('utf-8', errors='replace').strip()
        if not code:
            raise RuntimeError('Empty pairing code from Lounge API')
        self.pairing_code = code
        self.pairing_code_exp = ts + 240
        return format_pairing_code(code)

    def register_dial_pairing_code(self, pairing_code):
        """Link a DIAL-supplied pairingCode from POST /dial/apps/YouTube."""
        if not pairing_code:
            return False
        token = self.refresh_lounge_token()
        form = urllib.parse.urlencode({
            'access_type': 'permanent',
            'app': DEFAULT_APP,
            'lounge_token': token,
            'pairing_code': pairing_code,
            'screen_id': self.screen_id,
            'screen_name': self.screen_name,
            'device_id': self.device_id,
        }).encode('utf-8')
        self._http(
            REGISTER_PAIRING_URL,
            data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=15,
        )
        return True

    def _bind_params(self, extra=None):
        extra = extra or {}
        params = {
            'device': 'LOUNGE_SCREEN',
            'id': self.device_id,
            'name': self.screen_name,
            'theme': self.theme,
            'mdx-version': '3',
            'loungeIdToken': self.lounge_token,
            'VER': '8',
            'v': '2',
            'CVER': '1',
            'app': DEFAULT_APP,
        }
        if 'RID' not in extra:
            with self._lock:
                params['RID'] = str(self.rid)
                self.rid += 1
        if self.sid:
            params['SID'] = self.sid
        if self.gsessionid:
            params['gsessionid'] = self.gsessionid
        if self.last_aid is not None:
            params['AID'] = str(self.last_aid)
        if extra:
            params.update(extra)
        return params

    def open_session(self):
        """Open a bc/bind session and extract SID and gsessionid."""
        self.refresh_lounge_token()
        with self._tx_cond:
            self.sid = ''
            self.gsessionid = ''
            self.last_aid = None
            self.ofs = 0
            self.rid = 1
            self.senders = {}
            self._sent_nav = None
            self._sent_volume = None
            self._pending_report = False
            self._pending_volume_at = None
            self._pending_force_volume = False
            self._remote_volume_until = 0.0
        query = urllib.parse.urlencode(self._bind_params({'TYPE': 'xmlhttp', 'deviceInfo': DEVICE_INFO}))
        body = urllib.parse.urlencode({'count': '0'}).encode('utf-8')
        raw = self._http(
            BIND_URL + '?' + query,
            data=body,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=20,
        )
        events = parse_bind_chunks(raw)
        self._handle_events(events)
        self.connected = bool(self.sid)
        return self.connected

    def poll_once(self, timeout=45):
        """Stream one bc/bind back-channel session and dispatch chunks incrementally."""
        if not self.sid:
            self.open_session()
        query = urllib.parse.urlencode(self._bind_params({
            'RID': 'rpc',
            'CI': '0',
            'TYPE': 'xmlhttp',
            't': '1',
        }))
        url = BIND_URL + '?' + query
        if self._http_stream is None:
            raw = self._http(url, data=None, headers=None, timeout=timeout)
            events = parse_bind_chunks(raw)
            self._handle_events(events)
            return events

        all_events = []
        resp = self._http_stream(url, data=None, headers=None, timeout=timeout)
        with self._lock:
            self._active_stream = resp
        try:
            buf = ''
            while not self._stop.is_set():
                line = resp.readline()
                if not line:
                    break
                text = line.decode('utf-8', errors='replace') if isinstance(line, bytes) else str(line)
                stripped = text.strip()
                if not buf and stripped.isdigit():
                    target_len = int(stripped)
                    chunk = ''
                    while len(chunk) < target_len and not self._stop.is_set():
                        part = resp.readline()
                        if not part:
                            break
                        chunk += part.decode('utf-8', errors='replace') if isinstance(part, bytes) else str(part)
                    events = parse_bind_chunks('%d\n%s' % (len(chunk), chunk))
                    if events:
                        all_events.extend(events)
                        self._handle_events(events)
                else:
                    buf += text
                    if buf.strip().endswith(']]'):
                        events = parse_bind_chunks(buf)
                        buf = ''
                        if events:
                            all_events.extend(events)
                            self._handle_events(events)
        finally:
            with self._lock:
                if self._active_stream is resp:
                    self._active_stream = None
            try:
                resp.close()
            except Exception:
                pass
        return all_events

    def send_events(self, events):
        """Send outbound screen events in one serialized bind POST.

        ``events`` is a list of (name, payload) pairs, for example nowPlaying
        and onStateChange. ``ofs`` counts the maps sent in this session and
        starts at 0.
        """
        if not events:
            return False
        with self._send_lock:
            if not self.sid:
                return False
            with self._lock:
                ofs = self.ofs
                self.ofs += len(events)
            form = {'count': str(len(events)), 'ofs': str(ofs)}
            for index, (name, payload) in enumerate(events):
                prefix = 'req%d_' % index
                form[prefix + '_sc'] = name
                for key, value in (payload or {}).items():
                    form[prefix + str(key)] = str(value).lower() if isinstance(value, bool) else str(value)
            query = urllib.parse.urlencode(self._bind_params({'TYPE': 'xmlhttp'}))
            url = BIND_URL + '?' + query
            body = urllib.parse.urlencode(form).encode('utf-8')
            headers = {'Content-Type': 'application/x-www-form-urlencoded'}
            try:
                if self._poster is not None:
                    self._poster.post(url, data=body, headers=headers, timeout=10)
                else:
                    self._http(url, data=body, headers=headers, timeout=10)
                return True
            except Exception as exc:
                self._log('Lounge (%s) send %s failed: %s' % (self.theme, '+'.join(n for n, _ in events), exc))
                return False

    def _cpn_for(self, video_id):
        """Return a stable client playback nonce for the current video."""
        if self._cpn[0] != video_id:
            alphabet = string.ascii_letters + string.digits + '-_'
            self._cpn = (video_id, ''.join(random.choice(alphabet) for _ in range(16)))
        return self._cpn[1]

    def player_state(self, info, now=None):
        """Map Kodi playback info and the pending cast request to a Lounge player state.

        Returns a dict with video_id, state, position, duration, list_id and
        index, or None when nothing was cast and Kodi plays nothing.
        """
        ts = self._clock() if now is None else now
        info = info or {}
        cast = self._cast
        kodi_vid = str(info.get('video_id') or '')
        kodi_active = bool(info.get('playing')) and valid_video_id(kodi_vid)
        if cast and not cast.get('started'):
            if kodi_active and kodi_vid == cast['video_id']:
                cast['started'] = True
            elif ts - cast['since'] < CAST_LOAD_TIMEOUT:
                return {
                    'video_id': cast['video_id'], 'state': STATE_LOADING,
                    'position': cast.get('start_time', 0.0), 'duration': 0.0,
                    'list_id': cast.get('list_id', ''), 'index': cast.get('index', 0),
                }
        if kodi_active:
            if cast and cast.get('video_ids') and kodi_vid not in cast['video_ids']:
                self._cast = {}
                cast = {}
            duration = float(info.get('duration') or 0.0)
            if duration <= 0:
                state = STATE_LOADING
            else:
                state = STATE_PAUSED if info.get('paused') else STATE_PLAYING
            index = int(info.get('queue_index') or 0)
            if (
                cast
                and len(cast.get('video_ids') or ()) == 1
                and kodi_vid == cast.get('video_id')
                and index == 0
                and cast.get('index', 0) > 0
            ):
                index = cast['index']
            return {
                'video_id': kodi_vid,
                'state': state,
                'position': float(info.get('position') or 0.0),
                'duration': duration,
                'list_id': cast.get('list_id', '') if cast else '',
                'index': index,
            }
        if cast:
            return {
                'video_id': cast['video_id'], 'state': STATE_STOPPED, 'position': 0.0,
                'duration': 0.0, 'list_id': cast.get('list_id', ''), 'index': cast.get('index', 0),
            }
        return None

    def _seek_to_cast_start(self, player):
        """Start a cast track at the position the remote was playing, once Kodi knows the duration."""
        cast = self._cast
        if not cast or not cast.get('started') or cast.get('seeked') or player['state'] == STATE_LOADING:
            return
        cast['seeked'] = True
        start = cast.get('start_time', 0.0)
        if player['video_id'] == cast['video_id'] and 1.0 < start < player['duration'] and player['position'] < start - 1.0:
            try:
                self._on_command('seekTo', {'newTime': start})
                player['position'] = start
            except Exception as exc:
                self._log('Lounge (%s) start seek failed: %s' % (self.theme, exc))

    def report_now_playing(self, state=None):
        """Push the current player state to connected YouTube remotes.

        Sends nowPlaying and onStateChange, plus onHasPreviousNextChanged and
        onVolumeChanged when those values changed since the last report.
        """
        with self._send_lock:
            info = (state if state is not None else self._get_state()) or {}
            player = self.player_state(info)
            if player is None:
                events = [
                    ('nowPlaying', {}),
                    ('onStateChange', {'state': STATE_IDLE, 'currentTime': 0, 'duration': 0,
                                       'loadedTime': 0, 'seekableStartTime': 0, 'seekableEndTime': 0}),
                ]
            else:
                self._seek_to_cast_start(player)
                duration = '%.3f' % player['duration']
                position = '%.3f' % player['position']
                loaded = duration if player['state'] in (STATE_PLAYING, STATE_PAUSED, STATE_LOADING) else '0'
                timing = {
                    'currentTime': position,
                    'duration': duration,
                    'loadedTime': loaded,
                    'seekableStartTime': '0',
                    'seekableEndTime': duration,
                    'cpn': self._cpn_for(player['video_id']),
                }
                now_playing = dict(timing, videoId=player['video_id'], state=player['state'])
                if player['list_id']:
                    now_playing['listId'] = player['list_id']
                    now_playing['currentIndex'] = player['index']
                events = [('nowPlaying', now_playing), ('onStateChange', dict(timing, state=player['state']))]
            nav = (bool(info.get('has_previous')), bool(info.get('has_next')))
            with self._lock:
                if nav != self._sent_nav:
                    self._sent_nav = nav
                    events.append(('onHasPreviousNextChanged', {'hasPrevious': nav[0], 'hasNext': nav[1]}))
                if 'volume' in info:
                    volume = (max(0, min(100, int(info['volume']))), bool(info.get('muted')))
                    remote_active = self._clock() < self._remote_volume_until
                    if not remote_active and volume != self._sent_volume:
                        self._sent_volume = volume
                        events.append(('onVolumeChanged', {'volume': volume[0], 'muted': volume[1]}))
            return self.send_events(events)

    def _read_live_volume(self):
        """Read current (volume, muted) directly from Kodi."""
        if self._get_volume is not None:
            vol, muted = self._get_volume()
            return (max(0, min(100, int(vol))), bool(muted))
        info = self._get_state() or {}
        return (max(0, min(100, int(info.get('volume', 100)))), bool(info.get('muted')))

    def _send_volume_update(self, vol=None, force=False):
        """Send one lightweight onVolumeChanged event under the send lock."""
        with self._send_lock:
            if vol is None:
                vol = self._read_live_volume()
            with self._lock:
                if not force and vol == self._sent_volume:
                    return False
                self._sent_volume = vol
            return self.send_events([('onVolumeChanged', {'volume': vol[0], 'muted': vol[1]})])

    def _has_tx_worker(self):
        return self._tx_thread is not None and self._tx_thread.is_alive()

    def request_report(self):
        """Queue a coalesced playback state push without blocking the caller."""
        if self._has_tx_worker():
            with self._tx_cond:
                self._pending_report = True
                self._tx_cond.notify_all()
            return True
        return self.report_now_playing()

    def _request_volume_snapshot(self):
        """Respond to getVolume without blocking the receive loop."""
        if self._has_tx_worker():
            with self._tx_cond:
                self._pending_force_volume = True
                self._tx_cond.notify_all()
            return True
        return self._send_volume_update(force=True)

    def notify_local_volume(self, volume, muted):
        """Schedule a live-volume check after a local Kodi volume change."""
        if not self.has_senders:
            return
        vol = (max(0, min(100, int(volume))), bool(muted))
        with self._tx_cond:
            now = self._clock()
            if vol == self._sent_volume:
                if self._pending_volume_at is not None and now >= self._remote_volume_until:
                    self._pending_volume_at = None
                return
            self._pending_volume_at = max(now + LOCAL_VOLUME_DEBOUNCE, self._remote_volume_until)
            self._tx_cond.notify_all()

    def _handle_set_volume(self, data):
        """Apply a remote setVolume command immediately without echoing stale volume."""
        has_abs = data.get('volume') is not None
        req_vol = None
        if has_abs:
            try:
                req_vol = int(round(float(data['volume'])))
            except (TypeError, ValueError):
                has_abs = False
        has_muted = data.get('muted') is not None
        req_muted = _parse_bool_arg(data['muted']) if has_muted else False

        with self._tx_cond:
            now = self._clock()
            self._remote_volume_until = now + REMOTE_VOLUME_HOLD
            prev_vol = self._sent_volume

        res = None
        try:
            res = self._on_command('setVolume', data)
        except Exception as exc:
            self._log('Lounge command setVolume failed: %s' % exc)

        actual_vol = None
        actual_muted = None
        if isinstance(res, dict):
            if 'volume' in res:
                actual_vol = max(0, min(100, int(res['volume'])))
            if 'muted' in res:
                actual_muted = bool(res['muted'])
        if actual_vol is None:
            if has_abs:
                actual_vol = max(0, min(100, req_vol))
            else:
                live_vol, live_muted = self._read_live_volume()
                actual_vol = live_vol
                if actual_muted is None:
                    actual_muted = live_muted
        if actual_muted is None:
            if has_muted:
                actual_muted = req_muted
            elif prev_vol is not None:
                actual_muted = prev_vol[1]
            else:
                actual_muted = False

        actual = (actual_vol, actual_muted)
        matched = has_abs and (actual_vol == req_vol) and ((not has_muted) or (actual_muted == req_muted))

        with self._tx_cond:
            now = self._clock()
            self._remote_volume_until = now + REMOTE_VOLUME_HOLD
            multi_sender = len(self.senders) > 1
            if multi_sender or not matched:
                self._pending_volume_at = now + REMOTE_VOLUME_DEBOUNCE
                self._tx_cond.notify_all()
            else:
                # Sole sender already holds this exact level; suppress redundant echo.
                self._sent_volume = actual
                self._pending_volume_at = None

    def drain_pending(self, now=None):
        """Send due coalesced playback and volume reports. Return True if work ran."""
        ran = False
        while True:
            ts = self._clock() if now is None else now
            do_report = False
            force_vol = False
            check_vol = False
            with self._tx_cond:
                if self._pending_report:
                    self._pending_report = False
                    do_report = True
                elif self._pending_force_volume:
                    self._pending_force_volume = False
                    force_vol = True
                elif self._pending_volume_at is not None and ts >= self._pending_volume_at:
                    self._pending_volume_at = None
                    check_vol = True
                else:
                    break
            try:
                if do_report:
                    self.report_now_playing()
                    ran = True
                elif force_vol:
                    self._send_volume_update(force=True)
                    ran = True
                elif check_vol:
                    self._send_volume_update(force=False)
                    ran = True
            except Exception as exc:
                self._log('Lounge (%s) outbound sync failed: %s' % (self.theme, exc))
        return ran

    def _update_senders(self, data):
        """Track connected remotes from a loungeStatus device list."""
        try:
            devices = json.loads(data.get('devices') or '[]')
        except (TypeError, ValueError):
            return
        senders = {}
        for dev in devices if isinstance(devices, list) else []:
            if isinstance(dev, dict) and dev.get('type') == 'REMOTE_CONTROL' and dev.get('id'):
                senders[str(dev['id'])] = str(dev.get('name') or dev.get('clientName') or 'remote')
        joined = [senders[k] for k in senders if k not in self.senders]
        left = [self.senders[k] for k in self.senders if k not in senders]
        self.senders = senders
        for name in joined:
            self._log('Lounge (%s) remote connected: %s' % (self.theme, name))
        for name in left:
            self._log('Lounge (%s) remote disconnected: %s' % (self.theme, name))
        if not senders:
            self._cast = {}
        elif joined:
            # A new remote needs the full state, not only changes.
            with self._tx_cond:
                self._sent_nav = None
                self._sent_volume = None
                self._remote_volume_until = 0.0
                self._pending_volume_at = None
            self.request_report()

    def _handle_events(self, events):
        for seq, name, args in events:
            if isinstance(seq, int):
                self.last_aid = seq
            data = args[0] if args and isinstance(args[0], dict) else {}
            if name == 'c' and args:
                self.sid = str(args[0])
            elif name == 'S' and args:
                self.gsessionid = str(args[0])
            elif name == 'noop':
                continue
            elif name == 'loungeStatus':
                self._update_senders(data)
            elif name == 'remoteConnected':
                rid = str(data.get('id') or '')
                if rid and rid not in self.senders and data.get('type', 'REMOTE_CONTROL') == 'REMOTE_CONTROL':
                    rname = str(data.get('name') or data.get('clientName') or 'remote')
                    self.senders[rid] = rname
                    self._log('Lounge (%s) remote connected: %s' % (self.theme, rname))
                with self._tx_cond:
                    self._sent_nav = None
                    self._sent_volume = None
                    self._remote_volume_until = 0.0
                    self._pending_volume_at = None
                self.request_report()
            elif name == 'remoteDisconnected':
                rid = str(data.get('id') or '')
                if rid and rid in self.senders:
                    rname = self.senders.pop(rid)
                    self._log('Lounge (%s) remote disconnected: %s' % (self.theme, rname))
                if not self.senders:
                    self._cast = {}
            elif name == 'getNowPlaying':
                self.request_report()
            elif name == 'getVolume':
                self._request_volume_snapshot()
            elif name == 'setVolume':
                self._log('Lounge (%s) command: setVolume' % self.theme)
                self._handle_set_volume(data)
            elif name in (
                'setPlaylist', 'addVideo', 'insertVideo', 'removeVideo',
                'clearPlaylist', 'play', 'pause', 'seekTo',
                'next', 'previous', 'stopVideo', 'setAutoplayMode',
            ):
                self._log('Lounge (%s) command: %s' % (self.theme, name))
                if name == 'setPlaylist' and valid_video_id(str(data.get('videoId') or '')):
                    index = str(data.get('currentIndex') or '0')
                    try:
                        start_time = float(data.get('currentTime') or 0.0)
                    except (TypeError, ValueError):
                        start_time = 0.0
                    vids_raw = str(data.get('videoIds') or '').strip()
                    vid_set = set(v.strip() for v in vids_raw.split(',') if valid_video_id(v.strip())) if vids_raw else set()
                    vid_set.add(str(data['videoId']))
                    self._cast = {
                        'video_id': str(data['videoId']),
                        'list_id': str(data.get('listId') or ''),
                        'index': int(index) if index.isdigit() else 0,
                        'start_time': start_time,
                        'since': self._clock(),
                        'started': False,
                        'video_ids': vid_set,
                    }
                    # Confirm the cast at once so the remote does not fall back to local playback.
                    self.request_report()
                elif name in ('addVideo', 'insertVideo'):
                    added_vid = str(data.get('videoId') or '').strip()
                    if self._cast and valid_video_id(added_vid):
                        self._cast.setdefault('video_ids', set()).add(added_vid)
                elif name == 'clearPlaylist':
                    self._cast = {}
                try:
                    self._on_command(name, data)
                except Exception as exc:
                    self._log('Lounge command %s failed: %s' % (name, exc))
                if name in ('setPlaylist', 'play', 'pause', 'seekTo', 'next', 'previous'):
                    self.request_report()
            else:
                self._log('Lounge (%s) event not handled: %s' % (self.theme, name))

    def _start_tx_worker(self):
        self._stop.clear()
        if self._tx_thread is None or not self._tx_thread.is_alive():
            self._tx_thread = threading.Thread(target=self._tx_loop, name='ytm4k-lounge-tx', daemon=True)
            self._tx_thread.start()

    def _tx_loop(self):
        while not self._stop.is_set():
            self.drain_pending()
            with self._tx_cond:
                if self._stop.is_set():
                    break
                if self._pending_report or self._pending_force_volume:
                    continue
                if self._pending_volume_at is not None:
                    wait = self._pending_volume_at - self._clock()
                    if wait <= 0:
                        continue
                    self._tx_cond.wait(timeout=wait)
                else:
                    self._tx_cond.wait()

    def start(self):
        self._stop.clear()
        self._start_tx_worker()
        self._thread = threading.Thread(target=self._run, name='ytm4k-lounge', daemon=True)
        self._thread.start()

    def _run(self):
        backoff = 2.0
        while not self._stop.is_set():
            try:
                if not self.sid:
                    self.open_session()
                    backoff = 2.0
                self.poll_once(timeout=40)
            except urllib.error.HTTPError as exc:
                self.sid = ''
                self.connected = False
                if exc.code in (401, 403, 410):
                    self.lounge_token = ''
                self._log('Lounge HTTP %s; reconnecting in %.0fs' % (exc.code, backoff))
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 60.0)
            except Exception as exc:
                self.sid = ''
                self.connected = False
                self._log('Lounge error: %s; retrying in %.0fs' % (exc, backoff))
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 60.0)

    def stop(self):
        self._stop.set()
        self.connected = False
        with self._tx_cond:
            stream = self._active_stream
            self._active_stream = None
            self._tx_cond.notify_all()
        if stream is not None:
            try:
                raw_sock = getattr(getattr(stream, 'fp', None), 'raw', None)
                sock_obj = getattr(raw_sock, '_sock', None)
                if sock_obj is not None:
                    sock_obj.shutdown(2)
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        if self._poster is not None:
            self._poster.close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if self._tx_thread is not None and self._tx_thread.is_alive():
            self._tx_thread.join(timeout=3.0)
