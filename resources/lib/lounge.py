# -*- coding: utf-8 -*-
"""
    YTM4K - YouTube Lounge screen receiver ("Watch on TV" / "Link with TV code").

    Implements the screen side of YouTube's Lounge protocol:
    - Generates/persists a screen_id and fetches a lounge_token
    - Requests a 12-digit TV pairing code for mobile YouTube app pairing
    - Maintains a long-poll bc/bind session to receive remote commands
      (setPlaylist, addVideo, insertVideo, removeVideo, play, pause,
      seekTo, setVolume, next, previous, getNowPlaying)
    - Reports playback state back to paired controllers

    Pure Python 3 standard library; HTTP openers are injectable for offline tests.

    SPDX-License-Identifier: GPL-2.0-only
"""

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


LOUNGE_BASE = 'https://www.youtube.com/api/lounge'
GENERATE_SCREEN_ID_URL = LOUNGE_BASE + '/pairing/generate_screen_id'
LOUNGE_TOKEN_URL = LOUNGE_BASE + '/pairing/get_lounge_token_batch'
PAIRING_CODE_URL = LOUNGE_BASE + '/pairing/get_pairing_code?ctx=pair'
REGISTER_PAIRING_URL = LOUNGE_BASE + '/pairing/register_pairing_code'
BIND_URL = LOUNGE_BASE + '/bc/bind'
DEFAULT_APP = 'ytm4k-kodi-v1'
USER_AGENT = 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version'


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


class LoungeReceiver(object):
    """YouTube Lounge receiver session running in a background thread."""

    def __init__(self, store, screen_name='Kodi YTM4K', on_command=None,
                 get_state=None, http_request=None, http_stream=None, log=None):
        self.store = store
        self.screen_name = str(screen_name or 'Kodi YTM4K')
        self._on_command = on_command or (lambda name, data: None)
        self._get_state = get_state or (lambda: {})
        self._http = http_request or _default_request
        self._http_stream = http_stream or (None if http_request else _default_open)
        self._log = log or (lambda msg: None)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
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

    def ensure_screen_id(self):
        saved = self.store.get_kv('lounge_screen_id')
        if saved:
            self.screen_id = str(saved)
            return self.screen_id
        raw = self._http(GENERATE_SCREEN_ID_URL, data=None, headers=None, timeout=15)
        sid = raw.decode('utf-8', errors='replace').strip()
        if not sid:
            raise RuntimeError('Empty screen_id from Lounge API')
        self.screen_id = sid
        self.store.set_kv('lounge_screen_id', sid)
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
            'id': self.store.get_or_create_device_uuid(),
            'name': self.screen_name,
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
        self.sid = ''
        self.gsessionid = ''
        self.last_aid = None
        self.ofs = 0
        with self._lock:
            self.rid = 1
        query = urllib.parse.urlencode(self._bind_params({'TYPE': 'xmlhttp'}))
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

    def send_event(self, event_name, payload=None):
        """Send an outbound screen event (for example nowPlaying or onStateChange)."""
        if not self.sid:
            return False
        with self._lock:
            self.ofs += 1
            ofs = self.ofs
        form = {
            'count': '1',
            'ofs': str(ofs),
            'req0__sc': event_name,
        }
        for key, value in (payload or {}).items():
            form['req0_' + str(key)] = str(value)
        query = urllib.parse.urlencode(self._bind_params({'TYPE': 'xmlhttp'}))
        try:
            self._http(
                BIND_URL + '?' + query,
                data=urllib.parse.urlencode(form).encode('utf-8'),
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                timeout=10,
            )
            return True
        except Exception as exc:
            self._log('Lounge send_event(%s) failed: %s' % (event_name, exc))
            return False

    def report_now_playing(self, state=None):
        """Push Kodi playback status back to paired YouTube controllers."""
        info = state if state is not None else self._get_state()
        if not info or not info.get('video_id'):
            return self.send_event('nowPlaying', {})
        # YouTube Lounge state codes: 1=playing, 2=paused, 3=buffering, -1=unstarted
        playing = info.get('playing', False)
        paused = info.get('paused', False)
        state_code = '2' if paused else ('1' if playing else '0')
        payload = {
            'videoId': info.get('video_id', ''),
            'currentTime': '%.1f' % float(info.get('position', 0.0)),
            'duration': '%.1f' % float(info.get('duration', 0.0)),
            'state': state_code,
            'listId': info.get('playlist_id', ''),
            'currentIndex': str(info.get('queue_index', 0)),
        }
        return self.send_event('nowPlaying', payload)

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
            elif name == 'getNowPlaying':
                self.report_now_playing()
            elif name in (
                'setPlaylist', 'addVideo', 'insertVideo', 'removeVideo',
                'clearPlaylist', 'play', 'pause', 'seekTo', 'setVolume',
                'next', 'previous', 'stopVideo', 'setAutoplayMode',
            ):
                try:
                    self._on_command(name, data)
                except Exception as exc:
                    self._log('Lounge command %s failed: %s' % (name, exc))
                if name in ('setPlaylist', 'play', 'pause', 'seekTo', 'next', 'previous'):
                    self.report_now_playing()

    def start(self):
        self._stop.clear()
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
        with self._lock:
            stream = self._active_stream
            self._active_stream = None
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
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
