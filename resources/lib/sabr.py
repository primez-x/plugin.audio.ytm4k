# -*- coding: utf-8 -*-
"""
    YTM4K - Pure-Python YouTube SABR / UMP audio stream client.

    Negotiates and demuxes audio-only SABR streams (such as 256 kbps Opus
    itag 774 and 256 kbps AAC itag 141) from googlevideo serverAbrStreamingUrl
    endpoints without external dependencies.

    Pure standard-library Python; zero Kodi imports.

    SPDX-License-Identifier: GPL-2.0-only
"""

import base64
import http.client
import re
import urllib.error
import urllib.parse
import urllib.request


SABR_TIMEOUT = 20
MAX_REDIRECTS = 8
MAX_REQUESTS = 120
MAX_TRACK_BYTES = 48 * 1024 * 1024
TV_USER_AGENT = (
    'Mozilla/5.0 (SMART-TV; Linux; Tizen 5.0) AppleWebKit/538.1 '
    '(KHTML, like Gecko) Version/5.0 TV Safari/538.1'
)
DEFAULT_CLIENT_VERSION = '7.20261202.16.00'
_REDIRECT_URL_RE = re.compile(r'https://[^/\s]+/videoplayback\?[^\x00-\x1f\s"\']+')


class SabrError(Exception):
    """Raised when SABR negotiation or UMP audio download fails."""


# --- Wire helpers ---

def pb_encode_varint(value):
    val = max(0, int(value))
    out = bytearray()
    while val > 0x7F:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.append(val)
    return bytes(out)


def pb_field_varint(field_num, value):
    return pb_encode_varint((field_num << 3) | 0) + pb_encode_varint(value)


def pb_field_bytes(field_num, data):
    raw = data.encode('utf-8') if isinstance(data, str) else bytes(data)
    return pb_encode_varint((field_num << 3) | 2) + pb_encode_varint(len(raw)) + raw


def pb_parse_fields(buf, start=0, end=None):
    """Parse top-level protobuf fields into {field_num: [(wire_type, value), ...]}."""
    limit = len(buf) if end is None else min(len(buf), end)
    pos = start
    fields = {}
    while pos < limit:
        tag = 0
        shift = 0
        while pos < limit:
            b = buf[pos]
            pos += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return fields
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            break
        if wire_type == 0:
            val = 0
            shift = 0
            while pos < limit:
                b = buf[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields.setdefault(field_num, []).append((0, val))
        elif wire_type == 1:
            if pos + 8 > limit:
                break
            fields.setdefault(field_num, []).append((1, bytes(buf[pos:pos + 8])))
            pos += 8
        elif wire_type == 2:
            length = 0
            shift = 0
            while pos < limit:
                b = buf[pos]
                pos += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if length < 0 or pos + length > limit:
                break
            fields.setdefault(field_num, []).append((2, bytes(buf[pos:pos + length])))
            pos += length
        elif wire_type == 5:
            if pos + 4 > limit:
                break
            fields.setdefault(field_num, []).append((5, bytes(buf[pos:pos + 4])))
            pos += 4
        else:
            break
    return fields


def _first_varint(fields, field_num, default=0):
    for wire, val in fields.get(field_num) or ():
        if wire == 0:
            return int(val)
    return default


def _first_bytes(fields, field_num):
    for wire, val in fields.get(field_num) or ():
        if wire == 2:
            return val
    return None


def ump_read_varint(buf, pos):
    """Read one YouTube UMP prefix-coded varint; return (value, next_pos) or None."""
    n = len(buf)
    if pos >= n:
        return None
    b0 = buf[pos]
    if (b0 & 0x80) == 0:
        return b0, pos + 1
    if (b0 & 0xC0) == 0x80:
        if pos + 1 >= n:
            return None
        return (b0 & 0x3F) | (buf[pos + 1] << 6), pos + 2
    if (b0 & 0xE0) == 0xC0:
        if pos + 2 >= n:
            return None
        return (b0 & 0x1F) | (buf[pos + 1] << 5) | (buf[pos + 2] << 13), pos + 3
    if (b0 & 0xF0) == 0xE0:
        if pos + 3 >= n:
            return None
        val = (b0 & 0x0F) | (buf[pos + 1] << 4) | (buf[pos + 2] << 12) | (buf[pos + 3] << 20)
        return val & 0xFFFFFFFF, pos + 4
    if pos + 4 >= n:
        return None
    val = buf[pos + 1] | (buf[pos + 2] << 8) | (buf[pos + 3] << 16) | (buf[pos + 4] << 24)
    return val & 0xFFFFFFFF, pos + 5


def _decode_ustreamer(raw_cfg):
    if isinstance(raw_cfg, (bytes, bytearray)):
        return bytes(raw_cfg)
    text = str(raw_cfg or '').strip()
    if not text:
        return b''
    padded = text + ('=' * (-len(text) % 4))
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            decoded = decoder(padded)
            if len(decoded) >= 16:
                return decoded
        except Exception:
            continue
    return b''


def build_abr_request(
    itag,
    ustreamer_bytes,
    player_time_ms=0,
    last_modified=0,
    xtags='',
    has_init=False,
    playback_cookie=b'',
    client_version='7.20250923.13.00',
    hl='en',
    gl='US',
):
    """Build a binary VideoPlaybackAbrRequest protobuf payload for audio-only SABR."""
    fmt_parts = [pb_field_varint(1, int(itag)), pb_field_varint(2, int(last_modified or 0))]
    if xtags:
        fmt_parts.append(pb_field_bytes(3, str(xtags)))
    fmt_msg = b''.join(fmt_parts)

    client_info_msg = b''.join((
        pb_field_bytes(1, hl or 'en'),
        pb_field_bytes(2, gl or 'US'),
        pb_field_varint(16, 7),  # TVHTML5 client name enum
        pb_field_bytes(17, client_version or '7.20250923.13.00'),
    ))

    client_state = b''.join((
        pb_field_varint(28, max(0, int(player_time_ms))),
        pb_field_varint(40, 1),  # AUDIO_ONLY
    ))

    parts = [pb_field_bytes(1, client_state)]
    if has_init:
        parts.append(pb_field_bytes(2, fmt_msg))
    parts.append(pb_field_bytes(5, ustreamer_bytes))
    parts.append(pb_field_bytes(16, fmt_msg))

    sc_parts = [pb_field_bytes(1, client_info_msg)]
    if playback_cookie:
        sc_parts.append(pb_field_bytes(3, playback_cookie))
    parts.append(pb_field_bytes(19, b''.join(sc_parts)))
    return b''.join(parts)


def demux_ump(raw_bytes, target_itag):
    """Demux one UMP HTTP response into segments for target_itag plus control signals."""
    buf = memoryview(raw_bytes)
    n = len(buf)
    headers_by_id = {}
    playback_cookie = None
    redirect_url = ''
    sabr_error = False
    off = 0

    while off < n:
        pt = ump_read_varint(buf, off)
        if pt is None:
            break
        ps = ump_read_varint(buf, pt[1])
        if ps is None:
            break
        ptype, psize, doff = pt[0], ps[0], ps[1]
        if psize < 0 or doff + psize > n:
            break
        part_end = doff + psize

        if ptype == 20:  # MediaHeader
            mh = pb_parse_fields(buf, doff, part_end)
            hid = _first_varint(mh, 1, 0)
            itag = _first_varint(mh, 3, 0)
            is_init = _first_varint(mh, 8, 0) == 1
            seq = _first_varint(mh, 9, 0)
            start_ms = _first_varint(mh, 11, 0)
            dur_ms = _first_varint(mh, 12, 0)
            headers_by_id[hid] = {
                'hid': hid,
                'itag': itag,
                'is_init': is_init,
                'seq': seq,
                'start_ms': start_ms,
                'dur_ms': dur_ms,
                'chunks': [],
            }
        elif ptype == 21:  # Media payload
            hv = ump_read_varint(buf, doff)
            if hv is not None:
                hid, pay_off = hv
                hdr = headers_by_id.get(hid)
                if hdr is not None and hdr['itag'] == int(target_itag) and pay_off < part_end:
                    hdr['chunks'].append(bytes(buf[pay_off:part_end]))
        elif ptype == 35:  # NextRequestPolicy
            nrp = pb_parse_fields(buf, doff, part_end)
            ck = _first_bytes(nrp, 7)
            if ck:
                playback_cookie = ck
        elif ptype in (33, 42, 43):  # SabrRedirect / SabrError
            sr = pb_parse_fields(buf, doff, part_end)
            raw_url = _first_bytes(sr, 1)
            if raw_url and 24 < len(raw_url) < 4096:
                try:
                    candidate = raw_url.decode('utf-8')
                    if _REDIRECT_URL_RE.fullmatch(candidate):
                        redirect_url = candidate
                except UnicodeDecodeError:
                    pass
            if not redirect_url:
                text = bytes(buf[doff:part_end]).decode('latin-1', 'ignore')
                m = _REDIRECT_URL_RE.search(text)
                if m:
                    redirect_url = m.group(0)
            if not redirect_url and ptype == 43:
                sabr_error = True

        off = part_end

    segments = []
    for hdr in headers_by_id.values():
        if hdr['itag'] == int(target_itag) and hdr['chunks']:
            segments.append({
                'is_init': hdr['is_init'],
                'seq': hdr['seq'],
                'start_ms': hdr['start_ms'],
                'dur_ms': hdr['dur_ms'],
                'data': b''.join(hdr['chunks']),
            })
    return {
        'segments': segments,
        'playback_cookie': playback_cookie,
        'redirect_url': redirect_url,
        'sabr_error': sabr_error,
    }


class _KeepAlivePoster(object):
    """Reuse one HTTP/1.1 keep-alive connection across sequential SABR chunk POSTs."""

    def __init__(self):
        self._scheme = ''
        self._host = ''
        self._conn = None

    def _connect(self, scheme, host, timeout):
        self.close()
        cls = http.client.HTTPSConnection if scheme == 'https' else http.client.HTTPConnection
        self._conn = cls(host, timeout=timeout)
        self._scheme = scheme
        self._host = host

    def __call__(self, url, body, headers, timeout):
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme or 'https'
        host = parsed.netloc
        path = parsed.path or '/'
        if parsed.query:
            path = path + '?' + parsed.query
        req_headers = dict(headers)
        req_headers['Connection'] = 'keep-alive'

        for attempt in range(2):
            if self._conn is None or self._scheme != scheme or self._host != host:
                self._connect(scheme, host, timeout)
            try:
                self._conn.request('POST', path, body=body, headers=req_headers)
                resp = self._conn.getresponse()
                status = int(resp.status or 200)
                raw = resp.read()
                if (resp.getheader('Connection') or '').lower() == 'close':
                    self.close()
                return status, raw
            except (OSError, http.client.HTTPException):
                self.close()
                if attempt:
                    raise

    def close(self):
        conn = self._conn
        self._conn = None
        self._scheme = ''
        self._host = ''
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _default_post(url, body, headers, timeout):
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', None)
            if status is None:
                status = resp.getcode()
            return int(status or 200), resp.read()
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return int(code), b''


def _with_sabr_params(url, rn):
    parsed = urllib.parse.urlsplit(url)
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    updated = [(k, v) for k, v in params if k not in ('alr', 'rn')]
    updated.append(('alr', 'yes'))
    updated.append(('rn', str(rn)))
    return urllib.parse.urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urllib.parse.urlencode(updated),
        parsed.fragment,
    ))


def fetch_sabr_audio(descriptor, post_fn=None, cancel_event=None, max_bytes=MAX_TRACK_BYTES, on_chunk=None):
    """Download complete audio bytes for a SABR stream descriptor, raising SabrError on failure."""
    sabr_url = str(descriptor.get('sabr_url') or '').strip()
    ustreamer_bytes = _decode_ustreamer(descriptor.get('ustreamer_config'))
    itag = int(descriptor.get('itag') or 0)
    if not sabr_url or not ustreamer_bytes or itag <= 0:
        raise SabrError('Incomplete SABR stream descriptor')

    owned_poster = None
    if post_fn is not None:
        poster = post_fn
    else:
        owned_poster = _KeepAlivePoster()
        poster = owned_poster

    last_modified = int(descriptor.get('last_modified') or 0)
    xtags = str(descriptor.get('xtags') or '')
    duration_ms = max(0, int(descriptor.get('duration') or 0) * 1000)
    client_version = str(descriptor.get('client_version') or DEFAULT_CLIENT_VERSION)
    hl = str(descriptor.get('hl') or 'en')
    gl = str(descriptor.get('gl') or 'US')
    headers = {
        'User-Agent': (descriptor.get('headers') or {}).get('User-Agent') or TV_USER_AGENT,
        'Origin': 'https://music.youtube.com',
        'Referer': 'https://music.youtube.com/',
        'Content-Type': 'application/x-protobuf',
    }

    current_url = sabr_url
    playback_cookie = b''
    has_init = False
    target_ms = 0
    last_seq = -1
    redirect_count = 0
    empty_count = 0
    out = bytearray()

    try:
        for rn in range(1, MAX_REQUESTS + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise SabrError('SABR download cancelled')

            req_bytes = build_abr_request(
                itag=itag,
                ustreamer_bytes=ustreamer_bytes,
                player_time_ms=target_ms,
                last_modified=last_modified,
                xtags=xtags,
                has_init=has_init,
                playback_cookie=playback_cookie,
                client_version=client_version,
                hl=hl,
                gl=gl,
            )
            try:
                status, raw = poster(_with_sabr_params(current_url, rn), req_bytes, headers, SABR_TIMEOUT)
            except (OSError, http.client.HTTPException) as exc:
                raise SabrError('SABR HTTP failed: %s' % exc) from exc

            if status != 200:
                raise SabrError('SABR endpoint returned HTTP %d' % status)

            demuxed = demux_ump(raw, target_itag=itag)
            if demuxed['playback_cookie']:
                playback_cookie = demuxed['playback_cookie']

            if demuxed['redirect_url']:
                redirect_count += 1
                if redirect_count > MAX_REDIRECTS:
                    raise SabrError('Too many SABR redirects')
                current_url = demuxed['redirect_url']
                continue

            segments = demuxed['segments']
            if not segments:
                if demuxed['sabr_error']:
                    raise SabrError('SABR server returned error frame')
                if has_init and len(out) > 0:
                    break
                empty_count += 1
                if empty_count >= 3:
                    raise SabrError('SABR returned no audio segments for itag %d' % itag)
                continue

            empty_count = 0
            redirect_count = 0
            progressed = False
            for seg in segments:
                chunk = b''
                if seg['is_init']:
                    if not has_init:
                        chunk = seg['data']
                        has_init = True
                        progressed = True
                else:
                    if seg['seq'] > last_seq:
                        chunk = seg['data']
                        last_seq = seg['seq']
                        progressed = True
                    end_ms = seg['start_ms'] + seg['dur_ms']
                    if end_ms > target_ms:
                        target_ms = end_ms
                if chunk:
                    if len(out) + len(chunk) > max_bytes:
                        raise SabrError('SABR stream exceeded size cap')
                    out.extend(chunk)
                    if on_chunk is not None:
                        on_chunk(chunk)

            if duration_ms > 0 and target_ms >= duration_ms - 250 and has_init:
                break
            if not progressed and has_init and target_ms > 0:
                break
    finally:
        if owned_poster is not None:
            owned_poster.close()

    if not has_init or not out:
        raise SabrError('SABR returned no playable audio data')
    return bytes(out)
