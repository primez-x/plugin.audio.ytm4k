# -*- coding: utf-8 -*-
"""
    YTM4K - Google TV device OAuth and YouTube Data API v3 helpers.

    The user supplies an OAuth client of type "TVs and Limited Input devices".
    Credentials and tokens live in the store's 0600 credentials file.

    Pure standard-library Python; zero Kodi imports. Both HTTP transports are
    injectable so tests run offline:

    - post_form(url, fields) -> dict: POST a form; return the JSON body, also
      for OAuth error replies (Google sends device-flow states as 4xx JSON).
    - get_json(url, headers, method='GET', body=None) -> dict: one Data API
      call; return the JSON body ({} for an empty reply); raise OAuthError on
      an HTTP error.

    SPDX-License-Identifier: GPL-2.0-only
"""

from concurrent.futures import ThreadPoolExecutor
import json
import time
import urllib.parse

import http_pool
from models import normalize_track


SCOPE = 'https://www.googleapis.com/auth/youtube'
DEVICE_CODE_URL = 'https://oauth2.googleapis.com/device/code'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
DATA_API_BASE = 'https://www.googleapis.com/youtube/v3/'

# Public YouTube TV client used by official Living Room / TVHTML5 device sign-in.
BUILTIN_TV_CLIENT_ID = '861556708454-d6dlm3lh05idd8npek18k6be8ba3oc68.apps.googleusercontent.com'
BUILTIN_TV_CLIENT_SECRET = 'SboVhoG9s0rNafixCSGGKXAT'

DEVICE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code'
DEFAULT_VERIFICATION_URL = 'https://www.google.com/device'
REFRESH_MARGIN = 60
PAGE_SIZE = 50
TIMEOUT = 15
PRIVACY_STATUSES = ('PRIVATE', 'PUBLIC', 'UNLISTED')
# Data API placeholders for entries the signed-out player cannot play.
_HIDDEN_TITLES = ('Private video', 'Deleted video')
_HIDDEN_PRIVACY = ('private', 'privacyStatusUnspecified')
_TOKEN_KEYS = ('access_token', 'refresh_token', 'expires_at', 'token_type')


class OAuthError(Exception):
    """OAuth or Data API failure; status holds the HTTP status when known."""

    def __init__(self, message, status=0):
        Exception.__init__(self, message)
        self.status = status


def _decode(raw):
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, UnicodeDecodeError) as exc:
        raise OAuthError('Invalid JSON response: %s' % exc)
    if not isinstance(data, dict):
        raise OAuthError('Unexpected JSON response')
    return data


def _default_post_form(url, fields, timeout=TIMEOUT):
    body = urllib.parse.urlencode(fields).encode('utf-8')
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'Accept': 'application/json',
    }
    try:
        status, _resp_headers, raw = http_pool.request(
            'POST', url, body=body, headers=headers,
            timeout=timeout, accept_gzip=True, idempotent=True,
        )
    except OSError as exc:
        raise OAuthError('Network error: %s' % exc)
    except Exception as exc:
        raise OAuthError('Network error: %s' % exc)
    if status >= 400:
        try:
            return _decode(raw)
        except OAuthError:
            raise OAuthError('HTTP %d from %s' % (status, url), status)
    return _decode(raw)


def _api_message(raw):
    try:
        error = json.loads(raw).get('error') if raw else None
    except (AttributeError, ValueError, UnicodeDecodeError):
        return ''
    if isinstance(error, dict):
        return str(error.get('message') or '')
    return str(error or '')


def _default_get_json(url, headers, method='GET', body=None, timeout=TIMEOUT):
    req_headers = dict(headers, Accept='application/json')
    data = None
    if body is not None:
        data = json.dumps(body, separators=(',', ':')).encode('utf-8')
        req_headers['Content-Type'] = 'application/json'
    try:
        status, _resp_headers, raw = http_pool.request(
            method, url, body=data, headers=req_headers,
            timeout=timeout, accept_gzip=True,
            idempotent=(str(method or 'GET').upper() == 'GET'),
        )
    except OSError as exc:
        raise OAuthError('Network error: %s' % exc)
    except Exception as exc:
        raise OAuthError('Network error: %s' % exc)
    if status >= 400:
        message = _api_message(raw) or 'HTTP %d' % status
        raise OAuthError('Data API %s failed: %s' % (method, message), status)
    return _decode(raw)


def _describe(reply):
    error = str(reply.get('error') or 'unknown_error')
    detail = str(reply.get('error_description') or '')
    return '%s: %s' % (error, detail) if detail else error


def _playlist_entry(entry):
    """Map one Data API playlistItem to a raw track dict, or None if unplayable."""
    if not isinstance(entry, dict):
        return None
    snippet = entry.get('snippet') or {}
    details = entry.get('contentDetails') or {}
    status = entry.get('status') or {}
    video_id = details.get('videoId') or (snippet.get('resourceId') or {}).get('videoId')
    owner = str(snippet.get('videoOwnerChannelTitle') or '')
    if status.get('privacyStatus') in _HIDDEN_PRIVACY:
        return None
    if not owner and snippet.get('title') in _HIDDEN_TITLES:
        return None
    if owner.endswith(' - Topic'):
        owner = owner[:-len(' - Topic')]
    return {
        'video_id': video_id or '',
        'title': snippet.get('title') or '',
        'artist': owner.strip(),
        'artist_id': snippet.get('videoOwnerChannelId') or '',
        'thumbnails': snippet.get('thumbnails') or {},
    }


class OAuthManager(object):
    """Google TV device-code sign-in, token refresh, and Data API v3 calls."""

    def __init__(self, store, client_id='', client_secret='', post_form=None, get_json=None,
                 allow_builtin=False):
        self.store = store
        self._client_id = str(client_id or '').strip()
        self._client_secret = str(client_secret or '').strip()
        self._post_form = post_form or _default_post_form
        self._get_json = get_json or _default_get_json
        self._allow_builtin = bool(allow_builtin)

    # --- Credentials ---

    def _custom_credentials(self):
        data = dict(self.store.load_oauth())
        if self._client_id:
            data['client_id'] = self._client_id
        if self._client_secret:
            data['client_secret'] = self._client_secret
        return data

    def _credentials(self):
        data = self._custom_credentials()
        if not (data.get('client_id') and data.get('client_secret')) and self._allow_builtin:
            data['client_id'] = BUILTIN_TV_CLIENT_ID
            data['client_secret'] = BUILTIN_TV_CLIENT_SECRET
        return data

    def client_mode(self):
        """Return 'custom_gcp', 'builtin_tv', 'partial', or 'none'."""
        custom = self._custom_credentials()
        has_id = bool(custom.get('client_id'))
        has_secret = bool(custom.get('client_secret'))
        if has_id and has_secret:
            return 'custom_gcp'
        if self._allow_builtin:
            return 'builtin_tv'
        if has_id or has_secret:
            return 'partial'
        return 'none'

    def _client_fields(self, data):
        if not (data.get('client_id') and data.get('client_secret')):
            raise OAuthError('OAuth client ID and client secret are not configured')
        return {'client_id': data['client_id'], 'client_secret': data['client_secret']}

    def _save_token(self, data, reply, now):
        stored = dict(self.store.load_oauth())
        if self._client_id:
            stored['client_id'] = self._client_id
        if self._client_secret:
            stored['client_secret'] = self._client_secret
        stored['access_token'] = reply['access_token']
        stored['expires_at'] = now + int(reply.get('expires_in') or 3600)
        stored['token_type'] = reply.get('token_type') or 'Bearer'
        # Refresh replies omit refresh_token; keep the stored one.
        if reply.get('refresh_token'):
            stored['refresh_token'] = reply['refresh_token']
        self.store.save_oauth(stored)
        return {
            'access_token': stored['access_token'],
            'refresh_token': stored.get('refresh_token', ''),
            'expires_at': stored['expires_at'],
        }

    def is_configured(self):
        data = self._credentials()
        return bool(data.get('client_id') and data.get('client_secret'))

    def credential_state(self):
        """Return 'custom_gcp', 'builtin_tv', 'missing_secret', 'missing_client_id', or 'none'."""
        custom = self._custom_credentials()
        has_id = bool(custom.get('client_id'))
        has_secret = bool(custom.get('client_secret'))
        if has_id and has_secret:
            return 'configured'
        if has_id:
            return 'missing_secret'
        if has_secret:
            return 'missing_client_id'
        if self._allow_builtin:
            return 'builtin_tv'
        return 'none'

    def client_id_hint(self):
        cid = str(self._custom_credentials().get('client_id') or '').strip()
        if not cid:
            return ''
        if len(cid) <= 18:
            return cid
        return '%s...%s' % (cid[:8], cid[-6:])

    def has_expired_token(self, now=None):
        data = self._credentials()
        if data.get('refresh_token') or not data.get('access_token'):
            return False
        ts = time.time() if now is None else now
        return float(data.get('expires_at') or 0) - REFRESH_MARGIN <= ts

    def is_signed_in(self, now=None):
        data = self._credentials()
        if data.get('refresh_token'):
            return True
        ts = time.time() if now is None else now
        return bool(data.get('access_token')) and float(data.get('expires_at') or 0) - REFRESH_MARGIN > ts

    def sign_out(self):
        """Forget the tokens; keep the stored OAuth client for the next sign-in."""
        data = self.store.load_oauth()
        kept = dict((key, value) for key, value in data.items() if key not in _TOKEN_KEYS)
        if kept:
            self.store.save_oauth(kept)
        else:
            self.store.clear_oauth()

    # --- Device flow ---

    def start_device_flow(self):
        fields = self._client_fields(self._credentials())
        reply = self._post_form(DEVICE_CODE_URL, {'client_id': fields['client_id'], 'scope': SCOPE})
        if reply.get('error') or not reply.get('device_code') or not reply.get('user_code'):
            raise OAuthError('Device code request failed: %s' % _describe(reply))
        return {
            'device_code': reply['device_code'],
            'user_code': reply['user_code'],
            'verification_url': (reply.get('verification_url') or reply.get('verification_uri')
                                 or DEFAULT_VERIFICATION_URL),
            'expires_in': int(reply.get('expires_in') or 1800),
            'interval': int(reply.get('interval') or 5),
        }

    def poll_device_token(self, device_code, now=None, timeout=None):
        """Poll once; raise OAuthError when the user denies access or the code expires."""
        data = self._credentials()
        fields = self._client_fields(data)
        fields.update({'device_code': device_code, 'grant_type': DEVICE_GRANT})
        if timeout is not None:
            try:
                reply = self._post_form(TOKEN_URL, fields, timeout=timeout)
            except TypeError:
                reply = self._post_form(TOKEN_URL, fields)
        else:
            reply = self._post_form(TOKEN_URL, fields)
        error = reply.get('error')
        if error == 'authorization_pending':
            return {'status': 'pending'}
        if error == 'slow_down':
            return {'status': 'slow_down'}
        if error:
            raise OAuthError('Sign-in failed: %s' % _describe(reply))
        if not reply.get('access_token'):
            raise OAuthError('Token reply has no access token')
        ts = time.time() if now is None else now
        return {'status': 'ok', 'token': self._save_token(data, reply, ts)}

    def get_access_token(self, now=None, force_refresh=False):
        """Return a token valid for over 60 s, refreshing when needed; None when signed out."""
        ts = time.time() if now is None else now
        data = self._credentials()
        token = data.get('access_token')
        if not force_refresh and token and float(data.get('expires_at') or 0) - REFRESH_MARGIN > ts:
            return token
        refresh_token = data.get('refresh_token')
        if not refresh_token:
            return None
        fields = self._client_fields(data)
        fields.update({'refresh_token': refresh_token, 'grant_type': 'refresh_token'})
        reply = self._post_form(TOKEN_URL, fields)
        if reply.get('error') == 'invalid_grant':
            # The user revoked access or the grant expired: sign-in is required again.
            self.sign_out()
            return None
        if reply.get('error') or not reply.get('access_token'):
            raise OAuthError('Token refresh failed: %s' % _describe(reply))
        return self._save_token(data, reply, ts)['access_token']

    def get_channel_info(self, access_token=None):
        """Return signed-in YouTube channel identity via Data API v3, or {} if none."""
        data = self._api('channels', {'part': 'snippet', 'mine': 'true'}, access_token)
        items = data.get('items') or []
        if not items or not isinstance(items[0], dict):
            return {}
        channel = items[0]
        snippet = channel.get('snippet') or {}
        handle = str(snippet.get('customUrl') or '').strip()
        if handle and not handle.startswith('@'):
            handle = '@' + handle
        return {
            'channel_id': str(channel.get('id') or '').strip(),
            'title': str(snippet.get('title') or '').strip(),
            'handle': handle,
        }

    # --- Data API v3 ---

    def _api(self, path, params, access_token=None, method='GET', body=None):
        token = access_token or self.get_access_token()
        if not token:
            raise OAuthError('Not signed in', 401)
        url = DATA_API_BASE + path + '?' + urllib.parse.urlencode(params, safe=',')
        headers = {'Authorization': 'Bearer ' + token}
        if method == 'GET':
            return self._get_json(url, headers)
        return self._get_json(url, headers, method=method, body=body)

    def _durations(self, video_ids, token):
        durations = {}
        unique = list(dict.fromkeys(video_ids))
        chunks = [unique[start:start + PAGE_SIZE] for start in range(0, len(unique), PAGE_SIZE)]
        if not chunks:
            return durations

        def _fetch_chunk(chunk):
            return self._api('videos', {'part': 'contentDetails', 'id': ','.join(chunk)}, token)

        if len(chunks) == 1:
            results = [_fetch_chunk(chunks[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
                results = list(pool.map(_fetch_chunk, chunks))

        for data in results:
            for video in data.get('items') or []:
                if isinstance(video, dict) and video.get('id'):
                    durations[video['id']] = (video.get('contentDetails') or {}).get('duration') or 0
        return durations

    def get_playlist_items_data_api(self, playlist_id, limit=200, access_token=None, stop_ids=None):
        token = access_token or self.get_access_token()
        if not token:
            raise OAuthError('Not signed in', 401)
        entries = []
        page_token = ''
        seen_tokens = set()
        known = stop_ids if isinstance(stop_ids, (set, frozenset)) else (set(stop_ids) if stop_ids else None)
        while len(entries) < limit:
            params = {'part': 'snippet,contentDetails,status', 'playlistId': playlist_id,
                      'maxResults': PAGE_SIZE}
            if page_token:
                params['pageToken'] = page_token
            data = self._api('playlistItems', params, token)
            page_count = 0
            page_new = 0
            for entry in data.get('items') or []:
                raw = _playlist_entry(entry)
                if raw and raw['video_id']:
                    entries.append(raw)
                    page_count += 1
                    if known is not None and raw['video_id'] not in known:
                        page_new += 1
            if known is not None and page_count > 0 and page_new == 0:
                break
            page_token = data.get('nextPageToken') or ''
            if not page_token or page_token in seen_tokens:
                break
            seen_tokens.add(page_token)
        entries = entries[:limit]
        durations = self._durations([raw['video_id'] for raw in entries], token)
        tracks = []
        for raw in entries:
            raw['duration'] = durations.get(raw['video_id'], 0)
            track = normalize_track(raw)
            if track:
                tracks.append(track)
        return tracks

    def get_liked_songs(self, limit=100, access_token=None, stop_ids=None):
        return self.get_playlist_items_data_api('LM', limit=limit, access_token=access_token, stop_ids=stop_ids)

    def create_playlist(self, title, description='', privacy='PRIVATE', access_token=None):
        cleaned = str(title or '').strip()
        if not cleaned:
            raise ValueError('Playlist title is required')
        status = str(privacy or 'PRIVATE').upper()
        if status not in PRIVACY_STATUSES:
            raise ValueError('Unknown privacy status: %s' % privacy)
        body = {'snippet': {'title': cleaned, 'description': str(description or '')},
                'status': {'privacyStatus': status.lower()}}
        data = self._api('playlists', {'part': 'snippet,status'}, access_token, 'POST', body)
        if not data.get('id'):
            raise OAuthError('Playlist reply has no ID')
        return data['id']

    def delete_playlist(self, playlist_id, access_token=None):
        try:
            self._api('playlists', {'id': playlist_id}, access_token, 'DELETE')
        except OAuthError:
            return False
        return True

    def add_playlist_item(self, playlist_id, video_id, access_token=None):
        body = {'snippet': {'playlistId': playlist_id,
                            'resourceId': {'kind': 'youtube#video', 'videoId': video_id}}}
        data = self._api('playlistItems', {'part': 'snippet'}, access_token, 'POST', body)
        if not data.get('id'):
            raise OAuthError('Playlist item reply has no ID')
        return data['id']
