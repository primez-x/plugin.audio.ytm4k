# -*- coding: utf-8 -*-
"""
    YTM4K - Self-contained QuickJS-NG + yt-dlp-ejs n/sig solver.

    Preprocesses YouTube's TV player script once per player version (cached on
    disk in profile_dir/ejs/) and keeps one persistent QuickJS-NG worker alive
    so per-track n and signature solving takes ~4 ms on ARMv7 CoreELEC boxes.

    Pure standard-library Python; zero Kodi imports.

    SPDX-License-Identifier: GPL-2.0-only
"""

import json
import os
import platform
import re
import selectors
import shutil
import subprocess
import threading
import time
import urllib.parse

import http_pool


TV_PAGE_URL = 'https://www.youtube.com/tv'
TV_USER_AGENT = (
    'Mozilla/5.0 (SMART-TV; Linux; Tizen 5.0) AppleWebKit/538.1 '
    '(KHTML, like Gecko) Version/5.0 TV Safari/538.1'
)
DEFAULT_TV_CLIENT_VERSION = '7.20261202.16.00'
PLAYER_META_TTL = 6 * 3600
HTTP_TIMEOUT = 20
PREPROCESS_TIMEOUT = 90
SOLVE_TIMEOUT = 10
# Loading the preprocessed player into QuickJS takes far longer than one solve on slow ARM boxes.
DAEMON_START_TIMEOUT = 25

_JS_URL_RE = re.compile(r'"jsUrl"\s*:\s*"([^"]+)"')
_CLIENT_VER_RE = re.compile(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([^"]+)"')
_PLAYER_ID_RE = re.compile(r'/s/player/([A-Za-z0-9_-]+)/')
_STS_RE = re.compile(r'signatureTimestamp:(\d+)')

_DAEMON_MJS = """import * as std from "qjs:std";
const pre = std.loadFile(scriptArgs[1]);
const _result = {};
(new Function("_result", pre))(_result);
std.out.puts("READY\\n");
std.out.flush();
while (true) {
  const line = std.in.getline();
  if (line === null) break;
  if (!line.trim()) continue;
  const out = {};
  try {
    const req = JSON.parse(line);
    if (req.n && typeof _result.n === "function") out.n = _result.n(req.n);
    if (req.sig && typeof _result.sig === "function") out.sig = _result.sig(req.sig);
  } catch (err) {
    out.error = String(err);
  }
  std.out.puts(JSON.stringify(out) + "\\n");
  std.out.flush();
}
"""


class SolverError(Exception):
    """Raised when QuickJS preprocessing or n/sig evaluation fails."""


def _arch_subdir():
    mach = (platform.machine() or '').lower()
    if mach.startswith('arm') or mach == 'aarch64':
        # CoreELEC runs 32-bit armv7l userspace on aarch64 kernels; check pointer width.
        import struct
        if struct.calcsize('P') == 4:
            return 'arm-linux'
        return 'arm-linux' if mach.startswith('arm') else 'aarch64-linux'
    if mach in ('x86_64', 'amd64'):
        return 'x86_64-linux'
    return ''


def _default_get(url):
    status, _resp_headers, raw = http_pool.request(
        'GET', url, headers={'User-Agent': TV_USER_AGENT},
        timeout=HTTP_TIMEOUT, accept_gzip=True,
    )
    if status >= 400:
        raise OSError('HTTP %d fetching %s' % (status, url))
    return raw.decode('utf-8', 'ignore')


class YouTubeJsSolver(object):
    """Persistent QuickJS-NG solver backed by cached yt-dlp-ejs preprocessed players."""

    def __init__(self, addon_path, profile_dir, store=None, fetcher=None, log=None):
        self.addon_path = str(addon_path)
        self.profile_dir = str(profile_dir)
        self.store = store
        self._fetcher = fetcher or _default_get
        self._log = log or (lambda msg: None)

        self._ejs_dir = os.path.join(self.profile_dir, 'ejs')
        self._bin_dir = os.path.join(self.profile_dir, 'bin')
        os.makedirs(self._ejs_dir, exist_ok=True)
        os.makedirs(self._bin_dir, exist_ok=True)

        self._lock = threading.Lock()
        self._proc = None
        self._stdout_buf = bytearray()
        self._loaded_player_id = ''
        self._sts = 0
        self._client_version = ''
        self._meta_loaded_at = 0.0
        self._test_mode = False
        self._cached_qjs_path = None
        self._closed = False

    def _bundled_qjs_path(self):
        if self._cached_qjs_path is not None:
            return self._cached_qjs_path
        sub = _arch_subdir()
        found = ''
        if sub:
            candidate = os.path.join(self.addon_path, 'resources', 'bin', sub, 'qjs')
            if os.path.isfile(candidate):
                found = candidate
            elif sub == 'aarch64-linux':
                # Allow arm-linux static binary fallback on aarch64 if no 64-bit build is bundled.
                fallback = os.path.join(self.addon_path, 'resources', 'bin', 'arm-linux', 'qjs')
                if os.path.isfile(fallback):
                    found = fallback
        self._cached_qjs_path = found
        return found

    def has_qjs_binary(self):
        return bool(self._bundled_qjs_path())

    def _stage_qjs(self):
        src = self._bundled_qjs_path()
        if not src:
            raise SolverError('No bundled QuickJS binary for platform %s' % platform.machine())
        dst = os.path.join(self._bin_dir, 'qjs')
        need_copy = (not os.path.isfile(dst)) or (os.path.getsize(dst) != os.path.getsize(src))
        if need_copy:
            tmp = dst + '.tmp'
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o755)
            os.replace(tmp, dst)
        else:
            try:
                os.chmod(dst, 0o755)
            except OSError:
                pass
        return dst

    def _daemon_script_path(self):
        path = os.path.join(self._ejs_dir, 'daemon.mjs')
        if not os.path.isfile(path):
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(_DAEMON_MJS)
        return path

    def _preprocessed_path(self, player_id):
        safe_id = re.sub(r'[^A-Za-z0-9_-]', '_', str(player_id or 'unknown'))
        return os.path.join(self._ejs_dir, 'preprocessed_%s.js' % safe_id)

    def _meta_expired(self, now=None):
        if self._test_mode:
            return False
        ts = time.time() if now is None else now
        return (not self._meta_loaded_at) or ((ts - self._meta_loaded_at) >= PLAYER_META_TTL)

    def _discover_tv_player(self):
        now = time.time()
        if self.store is not None:
            cached = self.store.get_kv('tv_player_meta')
            if isinstance(cached, dict) and (now - float(cached.get('updated_at') or 0)) < PLAYER_META_TTL:
                if cached.get('player_id') and cached.get('js_url') and cached.get('sts') and cached.get('client_version'):
                    self._sts = int(cached['sts'])
                    self._client_version = str(cached['client_version'])
                    self._meta_loaded_at = float(cached.get('updated_at') or now)
                    return cached

        html = self._fetcher(TV_PAGE_URL)
        m_js = _JS_URL_RE.search(html)
        if not m_js:
            raise SolverError('Could not locate TV player script URL')
        js_url = m_js.group(1)
        if js_url.startswith('/'):
            js_url = 'https://www.youtube.com' + js_url
        m_id = _PLAYER_ID_RE.search(js_url)
        player_id = m_id.group(1) if m_id else 'latest'
        m_ver = _CLIENT_VER_RE.search(html)
        client_version = m_ver.group(1) if m_ver else DEFAULT_TV_CLIENT_VERSION

        pre_path = self._preprocessed_path(player_id)
        sts = 0
        if os.path.isfile(pre_path) and self.store is not None:
            prev = self.store.get_kv('tv_player_meta') or {}
            if prev.get('player_id') == player_id and prev.get('sts'):
                sts = int(prev['sts'])

        player_js = ''
        if not sts or not os.path.isfile(pre_path):
            player_js = self._fetcher(js_url)
            m_sts = _STS_RE.search(player_js)
            sts = int(m_sts.group(1)) if m_sts else 20788

        meta = {
            'player_id': player_id,
            'js_url': js_url,
            'sts': sts,
            'client_version': client_version,
            'updated_at': now,
        }
        self._sts = sts
        self._client_version = client_version
        self._meta_loaded_at = now
        if self.store is not None:
            self.store.set_kv('tv_player_meta', meta)
        if not os.path.isfile(pre_path):
            self._preprocess_player(player_id, player_js)
        return meta

    def _preprocess_player(self, player_id, player_js):
        qjs = self._stage_qjs()
        ejs_src_dir = os.path.join(self.addon_path, 'resources', 'lib', 'ejs')
        lib_path = os.path.join(ejs_src_dir, 'yt.solver.lib.min.js')
        core_path = os.path.join(ejs_src_dir, 'yt.solver.core.min.js')
        if not (os.path.isfile(lib_path) and os.path.isfile(core_path)):
            raise SolverError('Bundled yt-dlp-ejs solver scripts are missing')

        with open(lib_path, 'r', encoding='utf-8') as fh:
            lib_js = fh.read()
        with open(core_path, 'r', encoding='utf-8') as fh:
            core_js = fh.read()

        req = {
            'type': 'player',
            'player': player_js,
            'requests': [{'type': 'n', 'challenges': ['abcdefgh12345678']}],
            'output_preprocessed': True,
        }
        runner_path = os.path.join(self._ejs_dir, 'preprocess_run.js')
        with open(runner_path, 'w', encoding='utf-8') as fh:
            fh.write(lib_js)
            fh.write('\nObject.assign(globalThis, lib);\n')
            fh.write(core_js)
            fh.write('\nconsole.log(JSON.stringify(jsc(')
            fh.write(json.dumps(req, separators=(',', ':')))
            fh.write(')));\n')
        try:
            proc = subprocess.run(
                [qjs, runner_path],
                capture_output=True,
                timeout=PREPROCESS_TIMEOUT,
            )
        finally:
            try:
                os.unlink(runner_path)
            except OSError:
                pass

        if proc.returncode != 0:
            raise SolverError('QuickJS preprocess failed: %s' % proc.stderr.decode('utf-8', 'ignore')[:200])
        try:
            parsed = json.loads(proc.stdout)
        except ValueError as exc:
            raise SolverError('Invalid preprocess JSON: %s' % exc) from exc
        preprocessed = parsed.get('preprocessed_player') or ''
        if not preprocessed:
            raise SolverError('Preprocess returned empty solver script')

        target = self._preprocessed_path(player_id)
        tmp = target + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(preprocessed)
        os.replace(tmp, target)
        # Prune older cached preprocessed player versions.
        keep_name = os.path.basename(target)
        for fname in os.listdir(self._ejs_dir):
            if fname.startswith('preprocessed_') and fname.endswith('.js') and fname != keep_name:
                try:
                    os.unlink(os.path.join(self._ejs_dir, fname))
                except OSError:
                    pass
        self._log('Preprocessed YouTube TV player %s (%d bytes)' % (player_id, len(preprocessed)))

    def _readline_timeout(self, proc, timeout):
        """Read one UTF-8 line from proc.stdout within timeout seconds using selectors."""
        nl = self._stdout_buf.find(b'\n')
        if nl != -1:
            line = bytes(self._stdout_buf[:nl + 1])
            del self._stdout_buf[:nl + 1]
            return line.decode('utf-8', 'replace')
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + float(timeout)
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SolverError('QuickJS daemon timed out after %.1fs' % float(timeout))
                events = sel.select(timeout=remaining)
                if not events:
                    raise SolverError('QuickJS daemon timed out after %.1fs' % float(timeout))
                chunk = os.read(fd, 4096)
                if not chunk:
                    if self._stdout_buf:
                        line = bytes(self._stdout_buf)
                        self._stdout_buf.clear()
                        return line.decode('utf-8', 'replace')
                    return ''
                self._stdout_buf.extend(chunk)
                nl = self._stdout_buf.find(b'\n')
                if nl != -1:
                    line = bytes(self._stdout_buf[:nl + 1])
                    del self._stdout_buf[:nl + 1]
                    return line.decode('utf-8', 'replace')

    def _stop_daemon_locked(self):
        proc = self._proc
        self._proc = None
        self._loaded_player_id = ''
        self._stdout_buf.clear()
        if proc is not None:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    def _ensure_daemon_locked(self, player_id):
        if self._closed:
            raise SolverError('JS solver closed')
        if self._proc is not None and self._proc.poll() is None and self._loaded_player_id == player_id:
            return
        self._stop_daemon_locked()
        qjs = self._stage_qjs()
        pre_path = self._preprocessed_path(player_id)
        if not os.path.isfile(pre_path):
            raise SolverError('Preprocessed player missing for %s' % player_id)
        daemon_path = self._daemon_script_path()
        proc = subprocess.Popen(
            [qjs, '--module', daemon_path, pre_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        try:
            ready = self._readline_timeout(proc, DAEMON_START_TIMEOUT).strip()
        except Exception:
            self._proc = proc
            self._stop_daemon_locked()
            raise
        if ready != 'READY':
            self._proc = proc
            self._stop_daemon_locked()
            raise SolverError('QuickJS daemon failed to start')
        self._proc = proc
        self._loaded_player_id = player_id

    def load_preprocessed_for_test(self, player_id, script_text):
        """Load a preprocessed script directly for offline unit tests."""
        with self._lock:
            target = self._preprocessed_path(player_id)
            with open(target, 'w', encoding='utf-8') as fh:
                fh.write(script_text)
            self._sts = 20788
            self._test_mode = True
            self._meta_loaded_at = time.time()
            self._ensure_daemon_locked(player_id)

    def get_sts(self):
        with self._lock:
            if self._sts and not self._meta_expired():
                return self._sts
            meta = self._discover_tv_player()
            return int(meta.get('sts') or 20788)

    def get_client_version(self):
        with self._lock:
            if self._client_version and not self._meta_expired():
                return self._client_version
            meta = self._discover_tv_player()
            return str(meta.get('client_version') or DEFAULT_TV_CLIENT_VERSION)

    def warm(self):
        """Ensure TV player script is preprocessed and the QuickJS daemon is warm."""
        with self._lock:
            if self._closed or not self.has_qjs_binary():
                return False
            meta = self._discover_tv_player()
            self._ensure_daemon_locked(meta['player_id'])
            return True

    def warm_async(self):
        """Warm the cached solver on a background daemon thread."""
        if not self.has_qjs_binary():
            return

        def _worker():
            try:
                self.warm()
            except Exception as exc:
                self._log('JS solver warm skipped: %s' % exc)

        threading.Thread(target=_worker, name='ytm4k-js-warm', daemon=True).start()

    def _query(self, payload):
        with self._lock:
            if self._closed:
                raise SolverError('JS solver closed')
            if not self._loaded_player_id or self._meta_expired():
                meta = self._discover_tv_player()
                player_id = meta['player_id']
            else:
                player_id = self._loaded_player_id
            wire = (json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8')
            for attempt in range(2):
                self._ensure_daemon_locked(player_id)
                try:
                    self._proc.stdin.write(wire)
                    self._proc.stdin.flush()
                    raw = self._readline_timeout(self._proc, SOLVE_TIMEOUT)
                    if not raw:
                        raise SolverError('QuickJS daemon closed unexpectedly')
                    data = json.loads(raw)
                    if data.get('error'):
                        raise SolverError('QuickJS eval error: %s' % data['error'])
                    return data
                except (OSError, ValueError, SolverError):
                    self._stop_daemon_locked()
                    if attempt:
                        raise

    def solve_n(self, n_value):
        if not n_value:
            return ''
        data = self._query({'n': str(n_value)})
        solved = data.get('n')
        if not isinstance(solved, str) or not solved:
            raise SolverError('No n solution returned')
        return solved

    def solve_sig(self, sig_value):
        if not sig_value:
            return ''
        data = self._query({'sig': str(sig_value)})
        solved = data.get('sig')
        if not isinstance(solved, str) or not solved:
            raise SolverError('No sig solution returned')
        return solved

    def decipher_url(self, url):
        """Replace the n query parameter in a googlevideo URL using the cached solver."""
        if not url:
            return url
        parsed = urllib.parse.urlsplit(url)
        params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        has_n = any(k == 'n' and v for k, v in params)
        if not has_n:
            return url
        out_params = []
        for k, v in params:
            if k == 'n' and v:
                out_params.append((k, self.solve_n(v)))
            else:
                out_params.append((k, v))
        return urllib.parse.urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urllib.parse.urlencode(out_params),
            parsed.fragment,
        ))

    def decipher_signature_cipher(self, cipher_str):
        """Resolve a signatureCipher query string into a deciphered direct stream URL."""
        parts = dict(urllib.parse.parse_qsl(str(cipher_str or ''), keep_blank_values=True))
        base_url = parts.get('url') or ''
        raw_sig = parts.get('s') or ''
        sp = parts.get('sp') or 'signature'
        if not base_url:
            raise SolverError('signatureCipher has no url')
        url = base_url
        if raw_sig:
            solved_sig = self.solve_sig(raw_sig)
            parsed = urllib.parse.urlsplit(url)
            q = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            q = [(k, v) for k, v in q if k != sp]
            q.append((sp, solved_sig))
            url = urllib.parse.urlunsplit((
                parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q), parsed.fragment,
            ))
        return self.decipher_url(url)

    def close(self):
        with self._lock:
            self._closed = True
            self._stop_daemon_locked()
