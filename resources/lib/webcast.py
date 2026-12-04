# -*- coding: utf-8 -*-
"""
    YTM4K - Unified local HTTP server for Web-Cast PWA, /setup onboarding,
    DASH manifests, Audio Proxy streaming, and DIAL endpoints.

    Security & shutdown invariants:
    - Validates Host header against local/loopback addresses (blocks DNS
      rebinding and HTTP header injection).
    - Requires Content-Type: application/json and matching Origin on /api/*
      POST routes (blocks browser CSRF simple requests).
    - Protects /api/setup/* write routes with a per-install Setup PIN embedded
      in the TV QR code.
    - Closes keep-alive sockets on any body/length parse error (prevents HTTP
      request smuggling).
    - Tracks all active client sockets with a 30 s timeout and shuts them down
      in close() so Kodi never hangs waiting for keep-alive threads on exit.

    Pure Python 3 standard library (http.server.ThreadingHTTPServer).

    SPDX-License-Identifier: GPL-2.0-only
"""

import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import selectors
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

import dial
import discovery
from models import (
    extract_playlist_id,
    extract_video_id,
    normalize_playback_mode,
    valid_video_id,
)


MAX_POST_BYTES = 256 * 1024
SOCKET_TIMEOUT = 30.0
SERVER_POLL_INTERVAL = 5.0
SSE_HEARTBEAT_SEC = 12.0
SSE_CACHE_TTL = 0.5
# After a DIAL launch the app reports 'running' while the remote joins the Lounge session.
DIAL_LAUNCH_GRACE = 60.0
_HOST_RE = re.compile(r'^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?\Z')


def _allowed_hosts(bind_address, port, extra_hosts=()):
    hosts = {'127.0.0.1', 'localhost', '[::1]'}
    if bind_address not in ('127.0.0.1', 'localhost'):
        lan_ip = discovery.get_local_ip()
        if lan_ip:
            hosts.add(lan_ip)
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                if info[4][0]:
                    hosts.add(info[4][0])
        except OSError:
            pass
    for item in extra_hosts:
        if item:
            hosts.add(str(item).lower())
    allowed = set()
    for h in hosts:
        low = h.lower()
        allowed.add('%s:%d' % (low, port))
        if port == 80:
            allowed.add(low)
    return allowed


class WebCastServer(object):
    """Unified embedded HTTP server owned by the YTM4K background service."""

    def __init__(
        self,
        controller,
        web_dir,
        manifest_store=None,
        audio_proxy=None,
        lounges=None,
        discovery=None,
        qr_module=None,
        bind_address='0.0.0.0',
        port=8765,
        device_uuid='',
        room_name='Kodi YTM4K',
        extra_allowed_hosts=(),
        log=None,
        get_status=None,
    ):
        self.controller = controller
        self._get_status = get_status or controller.get_status
        self.web_dir = str(web_dir)
        self.manifest_store = manifest_store
        self.audio_proxy = audio_proxy
        # Lounge receivers keyed by client theme ('cl' YouTube, 'm' YouTube Music).
        self.lounges = dict(lounges or {})
        self._dial_launch_until = 0.0
        self._dial_theme = 'cl'
        self.discovery = discovery
        self.qr_module = qr_module
        self.bind_address = bind_address
        self.device_uuid = str(device_uuid)
        self.room_name = str(room_name or 'Kodi YTM4K')
        self._extra_allowed_hosts = tuple(extra_allowed_hosts or ())
        self._log = log or (lambda msg: None)

        self._stop = threading.Event()
        self._sse_clients = set()
        self._sse_lock = threading.Lock()
        self._sse_cached_payload = None
        self._sse_cached_ts = 0.0
        self._sse_version = 0
        self._web_cache_lock = threading.Lock()
        self._web_cache = {}  # filename -> (mtime_ns, size, bytes)
        self._sock_lock = threading.Lock()
        self._active_sockets = set()
        self._worker_threads = set()

        self._server = self._build_server(bind_address, int(port))
        self.port = self._server.server_address[1]
        self._allowed = _allowed_hosts(bind_address, self.port, self._extra_allowed_hosts)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={'poll_interval': SERVER_POLL_INTERVAL},
            name='ytm4k-http',
            daemon=True,
        )
        self._thread.start()

    def _validate_host(self, raw_host):
        if not raw_host or any(ch.isspace() or ord(ch) < 32 for ch in raw_host):
            return None
        if not _HOST_RE.fullmatch(raw_host):
            return None
        low = raw_host.lower()
        if low in self._allowed:
            return low
        # Re-check current LAN IP in case DHCP/interface came up after server start
        if self.bind_address not in ('127.0.0.1', 'localhost'):
            lan_ip = discovery.get_local_ip()
            if lan_ip and low == ('%s:%d' % (lan_ip.lower(), self.port)):
                self._allowed.add(low)
                return low
        return None

    def _build_server(self, bind_address, port):
        outer = self

        class ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

            def __init__(self, server_address, handler_cls):
                self._wake_r, self._wake_w = socket.socketpair()
                self._wake_r.setblocking(False)
                self._wake_w.setblocking(False)
                self._shutdown_flag = False
                self._stopped_event = threading.Event()
                super(ReusableThreadingHTTPServer, self).__init__(server_address, handler_cls)

            def serve_forever(self, poll_interval=SERVER_POLL_INTERVAL):
                self._stopped_event.clear()
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(self.socket, selectors.EVENT_READ)
                        selector.register(self._wake_r, selectors.EVENT_READ)
                        while not self._shutdown_flag:
                            ready = selector.select(poll_interval)
                            if self._shutdown_flag:
                                break
                            for key, _events in ready:
                                if key.fileobj is self.socket:
                                    self._handle_request_noblock()
                                else:
                                    try:
                                        self._wake_r.recv(64)
                                    except OSError:
                                        pass
                            self.service_actions()
                finally:
                    self._shutdown_flag = False
                    self._stopped_event.set()

            def shutdown(self):
                self._shutdown_flag = True
                try:
                    self._wake_w.send(b'x')
                except OSError:
                    pass
                self._stopped_event.wait()

            def server_close(self):
                super(ReusableThreadingHTTPServer, self).server_close()
                for s in (self._wake_r, self._wake_w):
                    try:
                        s.close()
                    except OSError:
                        pass

            def process_request_thread(self, request, client_address):
                cur = threading.current_thread()
                with outer._sock_lock:
                    outer._active_sockets.add(request)
                    outer._worker_threads.add(cur)
                try:
                    request.settimeout(SOCKET_TIMEOUT)
                    super(ReusableThreadingHTTPServer, self).process_request_thread(request, client_address)
                finally:
                    with outer._sock_lock:
                        outer._active_sockets.discard(request)
                        outer._worker_threads.discard(cur)

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            timeout = SOCKET_TIMEOUT

            def log_message(self, fmt, *args):
                pass

            def _send_bytes(self, code, content_type, body, extra_headers=None, head_only=False):
                if isinstance(body, str):
                    body = body.encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)

            def _send_json(self, code, payload, allow_gzip=False):
                raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                extra = None
                if allow_gzip and len(raw) >= 1024 and 'gzip' in (self.headers.get('Accept-Encoding') or '').lower():
                    raw = gzip.compress(raw, compresslevel=6)
                    extra = {'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'}
                self._send_bytes(code, 'application/json; charset=utf-8', raw, extra_headers=extra)

            def _check_host(self):
                host = outer._validate_host(self.headers.get('Host', ''))
                if host is None:
                    self.close_connection = True
                    self._send_json(403, {'error': 'Forbidden Host header'})
                    return None
                return host

            def _check_post_security(self, host, require_json=True):
                origin = self.headers.get('Origin')
                if origin:
                    origin_netloc = urlparse(origin).netloc.lower()
                    if origin_netloc != host:
                        self.close_connection = True
                        self._send_json(403, {'error': 'Cross-origin POST rejected'})
                        return False
                if require_json:
                    ctype = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
                    if ctype != 'application/json':
                        self.close_connection = True
                        self._send_json(415, {'error': 'Content-Type must be application/json'})
                        return False
                return True

            def _read_body(self):
                raw_len = self.headers.get('Content-Length')
                if raw_len is None:
                    return b''
                raw_len = raw_len.strip()
                if not raw_len.isdigit():
                    self.close_connection = True
                    raise ValueError('Invalid Content-Length')
                length = int(raw_len)
                if length > MAX_POST_BYTES:
                    self.close_connection = True
                    raise OverflowError('Request body too large')
                return self.rfile.read(length) if length > 0 else b''

            def _read_json(self):
                raw = self._read_body()
                if not raw:
                    return {}
                try:
                    data = json.loads(raw)
                except (UnicodeDecodeError, ValueError):
                    self.close_connection = True
                    raise ValueError('Invalid JSON payload')
                if not isinstance(data, dict):
                    self.close_connection = True
                    raise ValueError('JSON body must be an object')
                return data

            def _check_setup_pin(self, data):
                verify = getattr(outer.controller, 'verify_setup_pin', None)
                if verify is None:
                    return True
                pin = self.headers.get('X-YTM4K-Pin') or str((data or {}).get('pin') or '')
                if not verify(pin):
                    self._send_json(403, {'error': 'Valid Setup PIN required (scan TV Setup QR code)'})
                    return False
                return True

            def _serve_web_file(self, filename, missing_msg, head_only=False):
                file_path = os.path.join(outer.web_dir, filename)
                try:
                    st = os.stat(file_path)
                    sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    self._send_bytes(404, 'text/plain; charset=utf-8', missing_msg, head_only=head_only)
                    return
                with outer._web_cache_lock:
                    cached = outer._web_cache.get(filename)
                if cached is not None and cached[0] == sig:
                    body = cached[1]
                else:
                    try:
                        with open(file_path, 'rb') as fh:
                            body = fh.read()
                    except OSError:
                        self._send_bytes(404, 'text/plain; charset=utf-8', missing_msg, head_only=head_only)
                        return
                    with outer._web_cache_lock:
                        outer._web_cache[filename] = (sig, body)
                self._send_bytes(200, 'text/html; charset=utf-8', body, head_only=head_only)

            def _serve_index(self, head_only=False):
                self._serve_web_file('index.html', b'Web-Cast UI missing', head_only=head_only)

            def _serve_auth(self, head_only=False):
                self._serve_web_file('auth.html', b'Sign-in page missing', head_only=head_only)

            def _serve_sse(self):
                self.close_connection = True
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'close')
                self.end_headers()
                event_flag = threading.Event()
                with outer._sse_lock:
                    outer._sse_clients.add(event_flag)
                last_payload = None
                try:
                    payload = outer._get_sse_status_payload()
                    self.wfile.write(('event: status\ndata: %s\n\n' % payload).encode('utf-8'))
                    self.wfile.flush()
                    last_payload = payload
                    while not outer._stop.is_set():
                        woke = event_flag.wait(timeout=SSE_HEARTBEAT_SEC)
                        event_flag.clear()
                        if outer._stop.is_set():
                            break
                        if woke:
                            payload = outer._get_sse_status_payload()
                            if payload != last_payload:
                                self.wfile.write(('event: status\ndata: %s\n\n' % payload).encode('utf-8'))
                                self.wfile.flush()
                                last_payload = payload
                        else:
                            self.wfile.write(b': keepalive\n\n')
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with outer._sse_lock:
                        outer._sse_clients.discard(event_flag)

            def do_HEAD(self):
                if self._check_host() is None:
                    return
                parsed = urlparse(self.path)
                path = parsed.path
                if path.startswith('/audio/'):
                    vid = path[len('/audio/'):].strip('/')
                    if outer.audio_proxy is None or not valid_video_id(vid):
                        self._send_bytes(404, 'text/plain', b'', head_only=True)
                        return
                    outer.audio_proxy.serve_request(self, vid)
                    return
                if path == '/':
                    self._serve_index(head_only=True)
                    return
                if path in ('/auth', '/setup'):
                    self._serve_auth(head_only=True)
                    return
                self._send_bytes(404, 'text/plain', b'', head_only=True)

            def do_GET(self):
                host = self._check_host()
                if host is None:
                    return
                base_url = 'http://%s' % host
                parsed = urlparse(self.path)
                path = parsed.path
                qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=False).items() if v}

                if path.startswith('/dash/'):
                    name = path[len('/dash/'):]
                    if outer.manifest_store is None:
                        self._send_bytes(404, 'text/plain', b'DASH store unavailable')
                        return
                    body = outer.manifest_store.read(name)
                    if body is None:
                        self._send_bytes(404, 'text/plain', b'Manifest not found')
                        return
                    self._send_bytes(200, 'application/dash+xml', body)
                    return

                if path.startswith('/audio/'):
                    vid = path[len('/audio/'):].strip('/')
                    if outer.audio_proxy is None or not valid_video_id(vid):
                        self._send_bytes(404, 'text/plain', b'Audio stream not found')
                        return
                    outer.audio_proxy.serve_request(self, vid)
                    return

                if path == '/dial/dd.xml':
                    xml = dial.device_description_xml(outer.room_name, outer.device_uuid, base_url)
                    self._send_bytes(
                        200,
                        'application/xml; charset=utf-8',
                        xml,
                        extra_headers={'Application-URL': base_url + '/dial/apps/'},
                    )
                    return

                if path in ('/dial/apps/YouTube', '/dial/apps/YouTube/'):
                    state, screen_id = outer.dial_status()
                    xml = dial.youtube_app_xml(state=state, screen_id=screen_id)
                    self._send_bytes(200, 'application/xml; charset=utf-8', xml)
                    return

                if path == '/':
                    self._serve_index()
                    return
                if path in ('/auth', '/setup'):
                    self._serve_auth()
                    return

                if path == '/api/events':
                    self._serve_sse()
                    return

                if path == '/api/qr.svg':
                    target = qs.get('data') or (base_url + '/')
                    if outer.qr_module is None:
                        self._send_bytes(400, 'text/plain', b'QR unavailable')
                        return
                    try:
                        svg = outer.qr_module.render_svg(target, scale=6, border=4)
                    except ValueError as exc:
                        self._send_bytes(400, 'text/plain', str(exc))
                        return
                    self._send_bytes(200, 'image/svg+xml; charset=utf-8', svg)
                    return

                try:
                    if path == '/api/status':
                        self._send_json(200, outer.controller.get_status())
                    elif path == '/api/rooms':
                        rooms = outer.discovery.list_rooms() if outer.discovery else []
                        self._send_json(200, {'rooms': rooms})
                    elif path == '/api/home':
                        self._send_json(200, outer.controller.get_home())
                    elif path == '/api/search':
                        query = qs.get('q', '').strip()
                        filt = qs.get('filter') or None
                        self._send_json(200, outer.controller.search(query, filt))
                    elif path == '/api/library':
                        self._send_json(200, outer.controller.get_library(), allow_gzip=True)
                    elif path == '/api/charts':
                        self._send_json(200, outer.controller.get_charts())
                    elif path == '/api/playlist':
                        self._send_json(200, outer.controller.get_playlist(qs.get('id', '')))
                    elif path == '/api/album':
                        self._send_json(200, outer.controller.get_album(qs.get('id', '')))
                    elif path == '/api/artist':
                        self._send_json(200, outer.controller.get_artist(qs.get('id', '')))
                    elif path == '/api/queue':
                        self._send_json(200, {'items': outer.controller.get_queue()})
                    elif path == '/api/lyrics':
                        self._send_json(
                            200,
                            outer.controller.get_lyrics(
                                title=qs.get('title', ''),
                                artist=qs.get('artist', ''),
                                album=qs.get('album', ''),
                                duration=int(qs['duration']) if qs.get('duration', '').isdigit() else 0,
                            ),
                        )
                    elif path == '/api/lounge/code':
                        # "Link with TV code" exists only in the YouTube app.
                        recv = outer.lounges.get('cl')
                        if recv is None:
                            self._send_json(503, {'error': 'Lounge receiver disabled'})
                        else:
                            code = recv.get_pairing_code(force=qs.get('refresh') == '1')
                            self._send_json(200, {'code': code, 'screen_id': recv.screen_id})
                    elif path == '/api/setup/status':
                        self._send_json(200, outer.controller.get_setup_status())
                    else:
                        self._send_json(404, {'error': 'Not found'})
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                except ValueError as exc:
                    self._send_json(400, {'error': str(exc)})
                except Exception as exc:
                    outer._log('GET %s error: %s' % (path, exc))
                    try:
                        self._send_json(500, {'error': str(exc)})
                    except OSError:
                        self.close_connection = True

            def do_POST(self):
                host = self._check_host()
                if host is None:
                    return
                base_url = 'http://%s' % host
                parsed = urlparse(self.path)
                path = parsed.path

                if path in ('/dial/apps/YouTube', '/dial/apps/YouTube/'):
                    try:
                        raw = self._read_body()
                    except OverflowError as exc:
                        self._send_bytes(413, 'text/plain', str(exc))
                        return
                    except ValueError as exc:
                        self._send_bytes(400, 'text/plain', str(exc))
                        return
                    launch = dial.parse_launch_payload(raw)
                    # topic=music launches come from YouTube Music, which joins the
                    # Lounge with theme 'm' even when the launch says theme=cl.
                    theme = 'm' if launch['topic'] == 'music' else (launch['theme'] or 'cl')
                    recv = outer.lounges.get(theme)
                    outer._log('DIAL launch from %s: theme=%s topic=%s -> screen %s, pairingCode=%s' % (
                        self.client_address[0], launch['theme'] or '-', launch['topic'] or '-', theme,
                        'yes' if launch['pairing_code'] else 'no'))
                    if recv is None:
                        outer._log('DIAL launch rejected: no Lounge receiver for theme %s' % theme)
                        self._send_bytes(503, 'text/plain', b'')
                        return
                    status = 200 if outer.dial_status()[0] == 'running' else 201
                    if launch['pairing_code']:
                        try:
                            recv.register_dial_pairing_code(launch['pairing_code'])
                        except Exception as exc:
                            outer._log('DIAL pairing failed: %s' % exc)
                            self._send_bytes(503, 'text/plain', b'')
                            return
                    outer._dial_theme = theme
                    outer._dial_launch_until = time.time() + DIAL_LAUNCH_GRACE
                    try:
                        if launch['video_id'] and valid_video_id(launch['video_id']):
                            outer.controller.play_video_id(launch['video_id'])
                        elif launch['playlist_id']:
                            outer.controller.play_playlist(launch['playlist_id'])
                    except Exception as exc:
                        outer._log('DIAL launch playback failed: %s' % exc)
                    self._send_bytes(
                        status,
                        'text/plain',
                        b'',
                        extra_headers={'LOCATION': base_url + '/dial/apps/YouTube/run'},
                    )
                    return

                if not self._check_post_security(host, require_json=True):
                    return

                try:
                    data = self._read_json()
                except OverflowError as exc:
                    self._send_json(413, {'error': str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {'error': str(exc)})
                    return

                if path.startswith('/api/setup/') and not self._check_setup_pin(data):
                    return

                try:
                    if path == '/api/play':
                        result = outer.controller.play_request(data)
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/queue/add':
                        result = outer.controller.queue_add(data, play_next=False)
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/queue/next':
                        result = outer.controller.queue_add(data, play_next=True)
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/queue/remove':
                        idx = int(data.get('index', -1))
                        result = outer.controller.queue_remove(idx)
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/queue/clear':
                        result = outer.controller.queue_clear()
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/transport':
                        result = outer.controller.transport(data)
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/mode':
                        mode = data.get('mode')
                        if mode == 'toggle':
                            result = outer.controller.toggle_playback_mode(reopen=bool(data.get('reopen', True)))
                        else:
                            result = outer.controller.set_playback_mode(
                                normalize_playback_mode(mode),
                                reopen=bool(data.get('reopen', True)),
                            )
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/like':
                        result = outer.controller.toggle_like(data)
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/cast_url':
                        raw_url = str(data.get('url') or '').strip()
                        vid = extract_video_id(raw_url)
                        pid = extract_playlist_id(raw_url)
                        if vid:
                            result = outer.controller.play_video_id(vid)
                        elif pid:
                            result = outer.controller.play_playlist(pid)
                        else:
                            self._send_json(400, {'error': 'No YouTube or YouTube Music video/playlist ID found in URL'})
                            return
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/setup/oauth/save':
                        result = outer.controller.save_oauth_client(
                            str(data.get('client_id') or '').strip(),
                            str(data.get('client_secret') or '').strip(),
                        )
                        self._send_json(200, result)
                    elif path == '/api/setup/oauth/start':
                        result = outer.controller.start_oauth_device_flow()
                        self._send_json(200, result)
                    elif path == '/api/setup/oauth/poll':
                        result = outer.controller.poll_oauth_device_flow(str(data.get('device_code') or ''))
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/setup/oauth/logout':
                        result = outer.controller.sign_out_oauth()
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/setup/oauth/verify':
                        result = outer.controller.verify_account()
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/setup/oauth/clear':
                        result = outer.controller.clear_oauth_credentials()
                        outer.notify_status_change()
                        self._send_json(200, result)
                    elif path == '/api/setup/settings':
                        result = outer.controller.update_settings(data)
                        if data.get('room_name'):
                            outer.room_name = str(data['room_name'])
                            if outer.discovery is not None:
                                outer.discovery.room_name = outer.room_name
                            for recv in outer.lounges.values():
                                recv.screen_name = outer.room_name
                        outer.notify_status_change()
                        self._send_json(200, result)
                    else:
                        self._send_json(404, {'error': 'Not found'})
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                except ValueError as exc:
                    self._send_json(400, {'error': str(exc)})
                except Exception as exc:
                    outer._log('POST %s error: %s' % (path, exc))
                    try:
                        self._send_json(500, {'error': str(exc)})
                    except OSError:
                        self.close_connection = True

            def do_DELETE(self):
                if self._check_host() is None:
                    return
                parsed = urlparse(self.path)
                if parsed.path in ('/dial/apps/YouTube/run', '/dial/apps/YouTube/run/'):
                    outer._dial_launch_until = 0.0
                    outer.controller.transport({'action': 'stop'})
                    outer.notify_status_change()
                    self._send_bytes(200, 'text/plain', b'')
                    return
                self._send_bytes(404, 'text/plain', b'')

        return ReusableThreadingHTTPServer((bind_address, port), Handler)

    def dial_status(self):
        """Return (state, screen_id) for the DIAL YouTube app.

        The app is 'running' only during a launch grace period or while a remote
        is connected. The screenId belongs to the screen with connected remotes,
        else to the screen of the last launch.
        """
        active = [recv for recv in self.lounges.values() if recv.has_senders]
        if not active and time.time() >= self._dial_launch_until:
            return 'stopped', ''
        recv = active[0] if active else self.lounges.get(self._dial_theme)
        screen_id = ''
        if recv is not None:
            try:
                screen_id = recv.ensure_screen_id()
            except Exception as exc:
                self._log('DIAL screenId unavailable: %s' % exc)
        return 'running', screen_id

    def has_sse_clients(self):
        with self._sse_lock:
            return bool(self._sse_clients)

    def _get_sse_status_payload(self):
        now = time.monotonic()
        with self._sse_lock:
            if (
                self._sse_cached_payload is not None
                and (now - self._sse_cached_ts) < SSE_CACHE_TTL
            ):
                return self._sse_cached_payload
            ver = self._sse_version
        status = self._get_status()
        payload = json.dumps(status, ensure_ascii=False, separators=(',', ':'))
        with self._sse_lock:
            if self._sse_version == ver:
                self._sse_cached_payload = payload
                self._sse_cached_ts = time.monotonic()
        return payload

    def notify_status_change(self):
        with self._sse_lock:
            self._sse_version += 1
            self._sse_cached_payload = None
            for flag in list(self._sse_clients):
                flag.set()

    def close(self):
        self._stop.set()
        self.notify_status_change()
        # Shut down every active keep-alive / SSE socket so worker threads exit immediately.
        with self._sock_lock:
            sockets = list(self._active_sockets)
            workers = list(self._worker_threads)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._server.shutdown()
        self._server.server_close()
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=2.0)
