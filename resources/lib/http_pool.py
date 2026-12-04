# -*- coding: utf-8 -*-
"""
    YTM4K - Shared thread-safe HTTP/1.1 keep-alive pool with shared SSLContext.

    Reuses TCP/TLS connections per (scheme, host, port) across InnerTube,
    OAuth/Data API, SABR, AudioProxy, QuickJS discovery, Lyrics, SponsorBlock,
    and Lounge. Uses one module-level SSLContext so TLS CA bundles load once.

    Pure Python 3 standard library; zero Kodi imports.

    SPDX-License-Identifier: GPL-2.0-only
"""

import collections
import gzip
import http.client
import io
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse


SSL_CONTEXT = ssl.create_default_context()

MAX_IDLE_PER_HOST = 6
IDLE_TTL = 45.0
# A non-idempotent write never retries after bytes leave the socket, so the write reuses only recently active sockets.
WRITE_IDLE_TTL = 15.0
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_REUSABLE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
)


def _has_header(headers, name_lower):
    for key in headers:
        if key.lower() == name_lower:
            return True
    return False


def _is_socket_stale(conn):
    """Return True when a pooled HTTPConnection socket already closed or errored."""
    sock = getattr(conn, 'sock', None)
    if sock is None:
        return True
    try:
        readable, _, errored = select.select([sock], [], [sock], 0.0)
        return bool(readable or errored)
    except (OSError, ValueError):
        return True


def _close_conn(conn, force_shutdown=False):
    if conn is None:
        return
    if force_shutdown:
        sock = getattr(conn, 'sock', None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    try:
        conn.close()
    except Exception:
        pass


def _make_conn(scheme, host, port, timeout):
    if scheme == 'https':
        return http.client.HTTPSConnection(host, port or 443, timeout=timeout, context=SSL_CONTEXT)
    return http.client.HTTPConnection(host, port or 80, timeout=timeout)


def _split_url(url):
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or 'https').lower()
    if scheme not in ('http', 'https'):
        raise OSError('Unsupported URL scheme: %s' % scheme)
    host = parsed.hostname
    if not host:
        raise OSError('Missing host in URL')
    port = parsed.port or (443 if scheme == 'https' else 80)
    path = parsed.path or '/'
    if parsed.query:
        path = path + '?' + parsed.query
    return scheme, host, port, path


def _decompress_if_gzip(headers, raw):
    if not raw:
        return raw
    enc = (headers.get('Content-Encoding') or '').lower()
    if 'gzip' in enc:
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    return raw


class _PooledStreamResponse(object):
    """Streaming HTTPResponse wrapper that returns clean sockets to HTTPPool."""

    def __init__(self, pool, target, conn, resp):
        self._pool = pool
        self._target = target
        self._conn = conn
        self._resp = resp
        self.status = int(resp.status or 200)
        self.headers = resp.headers
        self._closed = False
        self._close_lock = threading.Lock()
        self._aborted = False

    def getcode(self):
        return self.status

    def read(self, amt=None):
        if amt is None or amt < 0:
            return self._resp.read()
        return self._resp.read(amt)

    def readline(self):
        return self._resp.readline()

    def shutdown_socket(self):
        """Force-unblock a thread waiting in read() or readline()."""
        self._aborted = True
        conn = self._conn
        if conn is not None:
            sock = getattr(conn, 'sock', None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self):
        # The lock stops a concurrent abort and reader close from returning one connection to the pool twice.
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            conn = self._conn
            resp = self._resp
            self._conn = None
            self._resp = None
        can_reuse = False
        if not self._aborted and resp is not None and conn is not None:
            conn_hdr = (resp.getheader('Connection') or '').lower()
            can_reuse = bool(resp.isclosed() and not getattr(resp, 'will_close', True) and conn_hdr != 'close')
        if resp is not None:
            try:
                resp.close()
            except Exception:
                can_reuse = False
        if conn is not None:
            if can_reuse:
                self._pool._checkin(self._target, conn)
            else:
                _close_conn(conn, force_shutdown=self._aborted)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            self._aborted = True
        self.close()
        return False


class HTTPPool(object):
    """Thread-safe per-host HTTP/1.1 connection pool with shared SSLContext."""

    def __init__(self, max_idle_per_host=MAX_IDLE_PER_HOST, idle_ttl=IDLE_TTL):
        self._max_idle = max(1, int(max_idle_per_host))
        self._idle_ttl = float(idle_ttl)
        self._lock = threading.Lock()
        self._idle = {}  # (scheme, host, port) -> deque([(conn, monotonic_ts), ...])
        self._closed = False

    def _checkout(self, target, timeout, idle_ttl=None):
        now = time.monotonic()
        max_idle = self._idle_ttl if idle_ttl is None else min(self._idle_ttl, idle_ttl)
        stale = []
        chosen = None
        with self._lock:
            bucket = self._idle.get(target)
            while bucket:
                conn, ts = bucket.pop()
                if (now - ts) > max_idle or _is_socket_stale(conn):
                    stale.append(conn)
                    continue
                chosen = conn
                break
            if bucket is not None and not bucket:
                self._idle.pop(target, None)
        for dead in stale:
            _close_conn(dead)
        if chosen is not None:
            chosen.timeout = timeout
            sock = getattr(chosen, 'sock', None)
            if sock is not None:
                try:
                    sock.settimeout(timeout)
                except OSError:
                    _close_conn(chosen)
                    chosen = None
        if chosen is not None:
            return chosen, True
        scheme, host, port = target
        return _make_conn(scheme, host, port, timeout), False

    def _checkin(self, target, conn):
        if conn is None or getattr(conn, 'sock', None) is None:
            _close_conn(conn)
            return
        now = time.monotonic()
        evicted = None
        with self._lock:
            if self._closed:
                evicted = conn
            else:
                bucket = self._idle.get(target)
                if bucket is None:
                    bucket = collections.deque()
                    self._idle[target] = bucket
                if len(bucket) >= self._max_idle:
                    evicted, _ = bucket.popleft()
                bucket.append((conn, now))
        if evicted is not None:
            _close_conn(evicted)

    def evict(self, conn):
        """Remove and close a specific connection if currently idle in the pool."""
        if conn is None:
            return
        removed = False
        with self._lock:
            for target, bucket in list(self._idle.items()):
                for entry in list(bucket):
                    if entry[0] is conn:
                        bucket.remove(entry)
                        removed = True
                if not bucket:
                    self._idle.pop(target, None)
        if removed:
            _close_conn(conn)

    def _send_once(self, method, target, path, body, req_headers, timeout, can_retry,
                   stop_event=None, on_conn=None):
        """Send one HTTP request, retrying once only on a stale reused socket when safe."""
        max_attempts = 2
        for attempt in range(max_attempts):
            if stop_event is not None and stop_event.is_set():
                raise OSError('HTTP request cancelled')
            conn, reused = self._checkout(target, timeout, idle_ttl=None if can_retry else WRITE_IDLE_TTL)
            if on_conn is not None:
                on_conn(conn)
            bytes_sent = False
            try:
                conn.request(method, path, body=body, headers=req_headers)
                bytes_sent = True
                resp = conn.getresponse()
                return conn, resp
            except _REUSABLE_ERRORS:
                _close_conn(conn)
                if on_conn is not None:
                    on_conn(None)
                if stop_event is not None and stop_event.is_set():
                    raise
                # Never retry a non-idempotent write after request bytes left the socket.
                retry_allowed = (attempt == 0) and reused and (can_retry or not bytes_sent)
                if not retry_allowed:
                    raise
            except Exception:
                _close_conn(conn)
                if on_conn is not None:
                    on_conn(None)
                raise

    def request(self, method, url, body=None, headers=None, timeout=15,
                accept_gzip=True, follow_redirects=5, idempotent=None,
                stop_event=None, on_conn=None):
        """Execute an HTTP request and return (status, headers, raw_bytes)."""
        verb = str(method or 'GET').upper()
        can_retry = (verb in ('GET', 'HEAD', 'OPTIONS')) if idempotent is None else bool(idempotent)
        current_url = url
        current_method = verb
        current_body = body

        for _hop in range(max(0, int(follow_redirects)) + 1):
            scheme, host, port, path = _split_url(current_url)
            target = (scheme, host, port)
            req_headers = dict(headers or {})
            if not _has_header(req_headers, 'connection'):
                req_headers['Connection'] = 'keep-alive'
            if accept_gzip and not _has_header(req_headers, 'accept-encoding'):
                req_headers['Accept-Encoding'] = 'gzip'

            conn, resp = self._send_once(
                current_method, target, path, current_body, req_headers, timeout,
                can_retry=can_retry, stop_event=stop_event, on_conn=on_conn,
            )
            try:
                status = int(resp.status or 200)
                resp_headers = resp.headers
                raw = resp.read()
                conn_hdr = (resp.getheader('Connection') or '').lower()
                will_close = getattr(resp, 'will_close', False) or (conn_hdr == 'close')
            except Exception:
                _close_conn(conn)
                if on_conn is not None:
                    on_conn(None)
                raise
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            if on_conn is not None:
                on_conn(None)
            if will_close:
                _close_conn(conn)
            else:
                self._checkin(target, conn)

            location = resp_headers.get('Location')
            if status in _REDIRECT_CODES and location and _hop < follow_redirects:
                current_url = urllib.parse.urljoin(current_url, location)
                if status in (301, 302, 303) and current_method not in ('GET', 'HEAD'):
                    current_method = 'GET'
                    current_body = None
                    can_retry = True
                continue

            if accept_gzip:
                raw = _decompress_if_gzip(resp_headers, raw)
            return status, resp_headers, raw

        raise OSError('Too many HTTP redirects')

    def open_stream(self, method, url, body=None, headers=None, timeout=15,
                    follow_redirects=5, idempotent=None, stop_event=None):
        """Open a streaming HTTP response; raise HTTPError for status >= 400."""
        verb = str(method or 'GET').upper()
        can_retry = (verb in ('GET', 'HEAD', 'OPTIONS')) if idempotent is None else bool(idempotent)
        current_url = url
        current_method = verb
        current_body = body

        for _hop in range(max(0, int(follow_redirects)) + 1):
            scheme, host, port, path = _split_url(current_url)
            target = (scheme, host, port)
            req_headers = dict(headers or {})
            if not _has_header(req_headers, 'connection'):
                req_headers['Connection'] = 'keep-alive'

            conn, resp = self._send_once(
                current_method, target, path, current_body, req_headers, timeout,
                can_retry=can_retry, stop_event=stop_event,
            )
            status = int(resp.status or 200)
            location = resp.getheader('Location')
            if status in _REDIRECT_CODES and location and _hop < follow_redirects:
                try:
                    resp.read(65536)
                    will_close = getattr(resp, 'will_close', True) or (
                        (resp.getheader('Connection') or '').lower() == 'close'
                    )
                    resp.close()
                except Exception:
                    will_close = True
                if will_close:
                    _close_conn(conn)
                else:
                    self._checkin(target, conn)
                current_url = urllib.parse.urljoin(current_url, location)
                if status in (301, 302, 303) and current_method not in ('GET', 'HEAD'):
                    current_method = 'GET'
                    current_body = None
                    can_retry = True
                continue

            if status >= 400:
                try:
                    err_body = resp.read(65536)
                except Exception:
                    err_body = b''
                resp_headers = resp.headers
                reason = resp.reason
                try:
                    resp.close()
                except Exception:
                    pass
                _close_conn(conn)
                raise urllib.error.HTTPError(
                    current_url, status, reason, resp_headers, io.BytesIO(err_body),
                )

            return _PooledStreamResponse(self, target, conn, resp)

        raise OSError('Too many HTTP redirects')

    def close(self):
        with self._lock:
            self._closed = True
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                _close_conn(conn)


DEFAULT_POOL = HTTPPool()


def request(method, url, body=None, headers=None, timeout=15,
            accept_gzip=True, follow_redirects=5, idempotent=None, stop_event=None):
    return DEFAULT_POOL.request(
        method, url, body=body, headers=headers, timeout=timeout,
        accept_gzip=accept_gzip, follow_redirects=follow_redirects,
        idempotent=idempotent, stop_event=stop_event,
    )


def open_stream(method, url, body=None, headers=None, timeout=15,
                follow_redirects=5, idempotent=None, stop_event=None):
    return DEFAULT_POOL.open_stream(
        method, url, body=body, headers=headers, timeout=timeout,
        follow_redirects=follow_redirects, idempotent=idempotent,
        stop_event=stop_event,
    )


def close_all():
    DEFAULT_POOL.close()


class KeepAlivePoster(object):
    """Stoppable HTTP/1.1 keep-alive POST helper backed by HTTPPool."""

    def __init__(self, timeout=10, stop_event=None, default_headers=None,
                 pool=None, idempotent=False):
        self._timeout = timeout
        self._stop = stop_event
        self._default_headers = dict(default_headers or {})
        self._pool = pool if pool is not None else DEFAULT_POOL
        self._idempotent = bool(idempotent)
        self._conn_lock = threading.Lock()
        self._active_conn = None
        self._last_conn = None

    def _set_active(self, conn):
        with self._conn_lock:
            self._active_conn = conn
            if conn is not None:
                self._last_conn = conn

    def close(self):
        with self._conn_lock:
            active = self._active_conn
            last = self._last_conn
            self._active_conn = None
            self._last_conn = None
        if active is not None:
            _close_conn(active, force_shutdown=True)
        if last is not None and last is not active:
            self._pool.evict(last)

    def post_status(self, url, data, headers=None, timeout=None, accept_gzip=False):
        """POST and return (status, raw_bytes)."""
        req_headers = dict(self._default_headers)
        if headers:
            req_headers.update(headers)
        effective_timeout = self._timeout if timeout is None else timeout
        status, _resp_headers, raw = self._pool.request(
            'POST', url, body=data, headers=req_headers, timeout=effective_timeout,
            accept_gzip=accept_gzip, follow_redirects=0,
            idempotent=self._idempotent, stop_event=self._stop,
            on_conn=self._set_active,
        )
        return status, raw

    def post(self, url, data, headers=None, timeout=None, accept_gzip=False):
        """POST and return raw_bytes, raising HTTPError for status >= 400."""
        req_headers = dict(self._default_headers)
        if headers:
            req_headers.update(headers)
        effective_timeout = self._timeout if timeout is None else timeout
        status, resp_headers, raw = self._pool.request(
            'POST', url, body=data, headers=req_headers, timeout=effective_timeout,
            accept_gzip=accept_gzip, follow_redirects=0,
            idempotent=self._idempotent, stop_event=self._stop,
            on_conn=self._set_active,
        )
        if status >= 400:
            raise urllib.error.HTTPError(url, status, 'HTTP %d' % status, resp_headers, io.BytesIO(raw))
        return raw
