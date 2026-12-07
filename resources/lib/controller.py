# -*- coding: utf-8 -*-
"""
    YTM4K - Shared runtime controller used by Web-Cast, Lounge, and Service.

    Connects Store, OAuthManager, YTMClient, Lyrics, and KodiBridge behind
    a single thread-safe API so Web-Cast HTTP endpoints and YouTube Lounge
    commands behave identically to Kodi UI actions.

    SPDX-License-Identifier: GPL-2.0-only
"""

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import kodi_bridge
from models import (
    normalize_playback_mode,
    normalize_track,
    valid_video_id,
)


HOME_TTL = 900
LIBRARY_TTL = 3600
LIKED_FULL_RECONCILE_TTL = 24 * 3600
CHARTS_TTL = 6 * 3600
CATALOG_TTL = 3600
# A playlist, album, or artist page expired by up to this many seconds renders from cache while a background
# refresh runs; an older entry is fetched live, so a listing is never more than one HOME_TTL past its expiry.
CATALOG_STALE_MAX_AGE = HOME_TTL
AUTH_VERIFY_TTL = 6 * 3600
AUTH_SUMMARY_CACHE_TTL = 5.0
AUTH_PROFILE_KV_KEY = 'auth_profile'
LIKED_COLD_LIMIT = 200
LIKED_FULL_LIMIT = 5000
LIBRARY_COLLECTION_LIMIT = 500
PLAYLIST_TRACK_LIMIT = 2000


def _fmt_timestamp(ts):
    try:
        val = float(ts or 0)
    except (TypeError, ValueError):
        return ''
    if val <= 0:
        return ''
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(val))


def _short_error(msg, max_len=72):
    text = ' '.join(str(msg or '').split())
    if len(text) <= max_len:
        return text
    return text[:max_len - 3].rstrip() + '...'


class YTMController(object):
    """Unified command and query facade for YTM4K."""

    def __init__(
        self,
        store,
        oauth,
        client,
        xbmc_mod,
        xbmcgui_mod,
        get_setting,
        set_setting,
        home_win=None,
        log=None,
    ):
        self.store = store
        self.oauth = oauth
        self.client = client
        self.xbmc = xbmc_mod
        self.xbmcgui = xbmcgui_mod
        self.get_setting = get_setting
        self.set_setting = set_setting
        self.home_win = home_win
        self._log = log or (lambda msg: None)
        self._lock = threading.RLock()
        self._lib_sync_lock = threading.Lock()
        self._refreshing_keys = set()
        self._refresh_lock = threading.Lock()
        self._sync_queue = []  # (keys tuple or None, force) requests waiting for _lib_sync_lock
        self._last_stream_sig = None
        self._auth_summary_cache = None  # (cache_key, monotonic_ts, summary_dict)

    def playback_mode(self):
        return normalize_playback_mode(self.get_setting('playback_mode', 'audio_only'))

    def room_name(self):
        return str(self.get_setting('room_name', 'Kodi YTM4K') or 'Kodi YTM4K')

    def get_brief_state(self):
        st = kodi_bridge.get_playback_state(self.xbmc, self.home_win)
        title = st.get('title') or ''
        if st.get('artist') and title:
            title = '%s - %s' % (st['artist'], title)
        return (title if st.get('playing') else ''), self.playback_mode()

    def get_status(self):
        st = kodi_bridge.get_playback_state(self.xbmc, self.home_win)
        summary = self.get_auth_summary()
        st['room_name'] = self.room_name()
        st['playback_mode'] = self.playback_mode()
        st['signed_in'] = summary['signed_in']
        st['oauth_configured'] = summary['oauth_configured']
        st['account_name'] = summary['account_name']
        st['account_handle'] = summary['account_handle']
        st['auth_status'] = summary['status_label']
        st['auth_validity'] = summary['validity']
        st['auth_premium'] = summary['premium']
        vid = st.get('video_id') or ''
        if vid:
            st['liked'] = st.get('liked') or self.store.is_favorite(vid)
        return st

    def get_setup_status(self):
        creds = self.store.load_oauth()
        summary = self.get_auth_summary()
        return {
            'room_name': self.room_name(),
            'playback_mode': self.playback_mode(),
            'audio_codec': self.get_setting('audio_codec', 'opus'),
            'hdr': self.get_setting('hdr', 'auto'),
            'signed_in': summary['signed_in'],
            'oauth_configured': summary['oauth_configured'],
            'has_client_id': bool(creds.get('client_id') or self.get_setting('oauth_client_id', '')),
            'has_credentials': summary['has_credentials'],
            'client_id_hint': summary['client_id_hint'],
            'credential_state': summary['credential_state'],
            'status_label': summary['status_label'],
            'method_label': summary['method_label'],
            'validity': summary['validity'],
            'validity_label': summary['validity_label'],
            'premium': summary['premium'],
            'premium_label': summary['premium_label'],
            'quality_label': summary['quality_label'],
            'account_name': summary['account_name'],
            'account_handle': summary['account_handle'],
            'checked_at': summary['checked_at'],
            'data_api_ok': summary['data_api_ok'],
            'tv_api_ok': summary['tv_api_ok'],
            'error': summary['error'],
        }

    # --- Account Status, Credentials & Verification ---

    def _oauth_signed_in(self, now=None):
        if now is not None:
            try:
                return bool(self.oauth.is_signed_in(now=now))
            except TypeError:
                pass
        return bool(self.oauth.is_signed_in())

    def _oauth_credential_state(self):
        fn = getattr(self.oauth, 'credential_state', None)
        if callable(fn):
            return fn()
        creds = self.store.load_oauth()
        cid = str(creds.get('client_id') or self.get_setting('oauth_client_id', '') or '').strip()
        sec = str(creds.get('client_secret') or '').strip()
        if cid and sec:
            return 'configured'
        if cid:
            return 'missing_secret'
        if sec:
            return 'missing_client_id'
        return 'none'

    def _oauth_client_id_hint(self):
        fn = getattr(self.oauth, 'client_id_hint', None)
        if callable(fn):
            return fn()
        creds = self.store.load_oauth()
        cid = str(creds.get('client_id') or self.get_setting('oauth_client_id', '') or '').strip()
        if not cid:
            return ''
        return cid if len(cid) <= 18 else ('%s...%s' % (cid[:8], cid[-6:]))

    def _oauth_has_expired_token(self, now=None):
        fn = getattr(self.oauth, 'has_expired_token', None)
        if callable(fn):
            return bool(fn(now=now))
        return False

    def _set_if_changed(self, key, value):
        target = str(value)
        current = str(self.get_setting(key, '') or '')
        if current != target:
            self.set_setting(key, target)
            return True
        return False

    def migrate_gui_credentials(self):
        """Move any Client Secret from Kodi settings into 0600 storage and sync Client ID."""
        gui_cid = str(self.get_setting('oauth_client_id', '') or '').strip()
        gui_sec = str(self.get_setting('oauth_client_secret', '') or '').strip()
        creds = self.store.load_oauth()
        stored_cid = str(creds.get('client_id') or '').strip()
        stored_sec = str(creds.get('client_secret') or '').strip()
        updated = False
        creds_changed = False

        if gui_sec:
            if gui_sec != stored_sec:
                creds['client_secret'] = gui_sec
                creds_changed = True
                updated = True
            self.set_setting('oauth_client_secret', '')

        if gui_cid and gui_cid != stored_cid:
            creds['client_id'] = gui_cid
            creds_changed = True
            updated = True
        elif not gui_cid and stored_cid:
            self._set_if_changed('oauth_client_id', stored_cid)

        if updated:
            self.store.save_oauth(creds)
        if hasattr(self.oauth, '_client_id'):
            self.oauth._client_id = str(creds.get('client_id') or gui_cid or '').strip()
        if hasattr(self.oauth, '_client_secret'):
            self.oauth._client_secret = str(creds.get('client_secret') or '').strip()
        if creds_changed:
            self.store.delete_kv(AUTH_PROFILE_KV_KEY)
        return creds_changed

    def _oauth_client_mode(self):
        fn = getattr(self.oauth, 'client_mode', None)
        if callable(fn):
            return fn()
        state = self._oauth_credential_state()
        if state == 'configured':
            return 'custom_gcp'
        if state == 'builtin_tv':
            return 'builtin_tv'
        return 'none'

    def _quality_label(self, signed_in=False, premium='none', last_stream=None):
        codec = str(self.get_setting('audio_codec', 'opus') or 'opus').lower()
        mode = self.playback_mode()
        hdr = str(self.get_setting('hdr', 'auto') or 'auto').lower()
        if last_stream is None:
            last_stream = self.store.get_kv('last_audio_stream')
        if not isinstance(last_stream, dict):
            last_stream = {}
        is_premium = signed_in and (premium == 'yes' or last_stream.get('tier') == 'premium_256k')
        if is_premium:
            audio_part = 'AAC 256 kbps (itag 141)' if codec == 'aac' else 'Opus 256 kbps (itag 774)'
            if mode == 'audio_only':
                return 'Premium: %s · Ad-free (SABR)' % audio_part
            hdr_label = {'auto': 'HDR Auto', 'on': 'HDR On', 'off': 'HDR Off'}.get(hdr, 'HDR Auto')
            return 'Premium %s · Video 4K60 (%s)' % (audio_part, hdr_label)
        audio_part = 'AAC ~131 kbps' if codec == 'aac' else 'Opus ~165 kbps'
        if mode == 'audio_only':
            return 'Audio: %s · Ad-free (signed-out player)' % audio_part
        hdr_label = {'auto': 'HDR Auto', 'on': 'HDR On', 'off': 'HDR Off'}.get(hdr, 'HDR Auto')
        return '%s · Video up to 4K60 DASH (%s)' % (audio_part, hdr_label)

    def invalidate_auth_summary(self):
        self._auth_summary_cache = None

    def cached_premium_status(self):
        """Return cached auth_profile premium value ('yes', 'no', 'unknown', or '')."""
        profile = self.store.get_kv(AUTH_PROFILE_KV_KEY)
        if not isinstance(profile, dict):
            return ''
        return str(profile.get('premium') or '')

    def record_resolved_stream(self, video_id, info):
        """Persist last resolved audio stream metadata and update Home properties on changes."""
        if not isinstance(info, dict):
            return
        itag = int(info.get('itag') or 0)
        bitrate = int(info.get('bitrate') or 0)
        mime = str(info.get('mime') or '')
        transport = str(info.get('transport') or 'direct')
        tier = str(info.get('tier') or 'standard')
        gain_db = info.get('gain_db')
        track_lufs = info.get('track_lufs')
        if self.home_win is not None:
            self.home_win.setProperty('YTM4K.StreamGainDb', '%.2f' % float(gain_db) if isinstance(gain_db, (int, float)) else '')
            self.home_win.setProperty('YTM4K.TrackLufs', '%.2f' % float(track_lufs) if isinstance(track_lufs, (int, float)) else '')
        sig = (itag, bitrate, mime, transport, tier)
        if sig == self._last_stream_sig:
            return
        if self._last_stream_sig is None:
            existing = self.store.get_kv('last_audio_stream')
            if isinstance(existing, dict):
                existing_sig = (
                    int(existing.get('itag') or 0),
                    int(existing.get('bitrate') or 0),
                    str(existing.get('mime') or ''),
                    str(existing.get('transport') or 'direct'),
                    str(existing.get('tier') or 'standard'),
                )
                if existing_sig == sig:
                    self._last_stream_sig = sig
                    if self.home_win is not None:
                        self.home_win.setProperty('YTM4K.StreamItag', str(itag) if itag else '')
                        self.home_win.setProperty('YTM4K.StreamBitrate', str(bitrate) if bitrate else '')
                        self.home_win.setProperty('YTM4K.StreamTier', tier)
                    return
        self._last_stream_sig = sig
        payload = {
            'video_id': str(video_id or ''),
            'itag': itag,
            'bitrate': bitrate,
            'mime': mime,
            'transport': transport,
            'tier': tier,
            'updated_at': time.time(),
        }
        self.store.set_kv('last_audio_stream', payload)
        self.invalidate_auth_summary()
        if self.home_win is not None:
            self.home_win.setProperty('YTM4K.StreamItag', str(itag) if itag else '')
            self.home_win.setProperty('YTM4K.StreamBitrate', str(bitrate) if bitrate else '')
            self.home_win.setProperty('YTM4K.StreamTier', tier)
        self.sync_auth_settings()

    def get_auth_summary(self, now=None):
        """Build a non-secret summary of sign-in state, credentials, validity, Premium, and quality."""
        signed_in = self._oauth_signed_in(now=now)
        cache_key = None
        if now is None:
            cache_key = (
                signed_in,
                getattr(self.store, '_kv_version', 0),
                getattr(self.store, '_oauth_version', 0),
                self.get_setting('audio_codec', 'opus'),
                self.playback_mode(),
                self.get_setting('hdr', 'auto'),
                getattr(self.oauth, '_client_id', ''),
                getattr(self.oauth, '_client_secret', ''),
            )
            cached = self._auth_summary_cache
            if (
                cached is not None
                and cached[0] == cache_key
                and (time.monotonic() - cached[1]) < AUTH_SUMMARY_CACHE_TTL
            ):
                return dict(cached[2])

        cred_state = self._oauth_credential_state()
        client_mode = self._oauth_client_mode()
        oauth_configured = bool(self.oauth.is_configured())
        has_credentials = cred_state in ('configured', 'missing_secret', 'missing_client_id')
        cid_hint = self._oauth_client_id_hint()
        expired_token = (not signed_in) and self._oauth_has_expired_token(now=now)
        profile = self.store.get_kv(AUTH_PROFILE_KV_KEY)
        if not isinstance(profile, dict):
            profile = {}

        method_map = {
            'configured': 'Google TV OAuth (Client ID + Secret saved)',
            'builtin_tv': 'Google TV OAuth (built-in TV client)',
            'missing_secret': 'Google TV OAuth (Client ID saved, Secret missing)',
            'missing_client_id': 'Google TV OAuth (Secret saved, Client ID missing)',
            'none': 'Signed-out mode (no OAuth client)',
        }
        method_label = method_map.get(cred_state, method_map['none'])

        account_name = ''
        account_handle = ''
        premium = 'none'
        validity = 'signed_out'
        checked_at = 0.0
        data_api_ok = None
        tv_api_ok = None
        error = ''

        if not signed_in:
            if expired_token or profile.get('status') == 'invalid':
                validity = 'invalid'
                error = str(profile.get('error') or 'Access token expired without refresh token')
                status_label = 'Session expired — sign in again'
                validity_label = 'Expired or revoked (sign in again)'
            else:
                status_label = 'Signed out'
                validity_label = 'Signed out (cloud library off)'
            premium_label = 'Not signed in (standard streams active)'
        else:
            account_name = str(profile.get('account_name') or '').strip()
            account_handle = str(profile.get('account_handle') or '').strip()
            checked_at = float(profile.get('checked_at') or 0.0)
            data_api_ok = profile.get('data_api_ok')
            tv_api_ok = profile.get('tv_api_ok')
            error = str(profile.get('error') or '').strip()
            p_status = str(profile.get('status') or '')
            p_premium = str(profile.get('premium') or 'unverified')

            if account_name and account_handle and account_handle.lower() not in account_name.lower():
                identity = '%s (%s)' % (account_name, account_handle)
            elif account_name or account_handle:
                identity = account_name or account_handle
            else:
                identity = 'Google TV OAuth'
            status_label = 'Signed in — %s' % identity

            checked_str = _fmt_timestamp(checked_at)
            if p_status == 'valid':
                validity = 'valid'
                validity_label = ('Valid (verified %s)' % checked_str) if checked_str else 'Valid (verified)'
            elif p_status == 'partial':
                validity = 'partial'
                validity_label = 'TV API ok — Data API v3 error (check details)'
            elif p_status == 'error':
                validity = 'error'
                validity_label = 'Check failed (%s)' % _short_error(error or 'network or API error', 48)
            else:
                validity = 'unverified'
                validity_label = 'Stored session (run Verify sign-in)'

            if p_premium == 'yes':
                premium = 'yes'
                premium_label = 'Premium detected (256 kbps SABR enabled)'
            elif p_premium == 'no':
                premium = 'no'
                premium_label = 'Standard account (no YouTube Premium)'
            elif p_status in ('valid', 'partial'):
                premium = 'unknown'
                premium_label = 'Not reported by TV API (attempts 256 kbps if eligible)'
            else:
                premium = 'unverified'
                premium_label = 'Not checked — run Verify sign-in'

        last_stream = self.store.get_kv('last_audio_stream')
        if not isinstance(last_stream, dict):
            last_stream = {}
        quality_label = self._quality_label(signed_in=signed_in, premium=premium, last_stream=last_stream)

        result = {
            'signed_in': signed_in,
            'oauth_configured': oauth_configured,
            'has_credentials': has_credentials,
            'credential_state': cred_state,
            'client_mode': client_mode,
            'client_id_hint': cid_hint,
            'account_name': account_name,
            'account_handle': account_handle,
            'validity': validity,
            'premium': premium,
            'checked_at': checked_at,
            'data_api_ok': data_api_ok,
            'tv_api_ok': tv_api_ok,
            'error': error,
            'last_stream': last_stream,
            'status_label': status_label,
            'method_label': method_label,
            'validity_label': validity_label,
            'premium_label': premium_label,
            'quality_label': quality_label,
        }
        if cache_key is not None:
            self._auth_summary_cache = (cache_key, time.monotonic(), dict(result))
        return result

    def sync_auth_settings(self, now=None):
        """Write read-only account status indicators to Kodi settings only when values change."""
        summary = self.get_auth_summary(now=now)
        updates = (
            ('auth_status', summary['status_label']),
            ('auth_method', summary['method_label']),
            ('auth_validity', summary['validity_label']),
            ('auth_premium', summary['premium_label']),
            ('auth_quality', summary['quality_label']),
            ('auth_is_signed_in', 'true' if summary['signed_in'] else 'false'),
            ('auth_has_credentials', 'true' if summary['has_credentials'] else 'false'),
        )
        changed = False
        for key, value in updates:
            if self._set_if_changed(key, value):
                changed = True
        return changed

    def auth_verification_stale(self, now=None):
        """Return True when signed in and live verification is missing, errored, or expired."""
        if not self._oauth_signed_in(now=now):
            return False
        profile = self.store.get_kv(AUTH_PROFILE_KV_KEY)
        if not isinstance(profile, dict) or not profile.get('checked_at'):
            return True
        if profile.get('status') not in ('valid', 'partial'):
            return True
        ts = time.time() if now is None else now
        return (ts - float(profile.get('checked_at') or 0.0)) >= AUTH_VERIFY_TTL

    def verify_account(self, now=None):
        """Verify stored OAuth session live against Data API v3 and TVHTML5, then sync settings."""
        ts = time.time() if now is None else now
        if not self._oauth_signed_in(now=ts):
            if self._oauth_has_expired_token(now=ts):
                self.store.set_kv(AUTH_PROFILE_KV_KEY, {
                    'status': 'invalid',
                    'checked_at': ts,
                    'error': 'Access token expired and no refresh token is stored.',
                })
            else:
                self.store.delete_kv(AUTH_PROFILE_KV_KEY)
            self.sync_auth_settings(now=ts)
            return self.get_auth_summary(now=ts)

        get_token = getattr(self.oauth, 'get_access_token', None)
        token = None
        if callable(get_token):
            try:
                token = get_token(now=ts)
            except Exception as exc:
                self.store.set_kv(AUTH_PROFILE_KV_KEY, {
                    'status': 'error',
                    'checked_at': ts,
                    'error': str(exc),
                })
                self.sync_auth_settings(now=ts)
                return self.get_auth_summary(now=ts)
            if not token:
                self.store.set_kv(AUTH_PROFILE_KV_KEY, {
                    'status': 'invalid',
                    'checked_at': ts,
                    'error': 'Session revoked or expired (invalid_grant). Sign in again.',
                })
                self.sync_auth_settings(now=ts)
                return self.get_auth_summary(now=ts)

        client_mode = self._oauth_client_mode()
        use_data_api = (client_mode == 'custom_gcp')

        def _probe_data_api(tok):
            if not use_data_api:
                return None, {}, ''
            fn = getattr(self.oauth, 'get_channel_info', None)
            if not callable(fn):
                return True, {}, ''
            try:
                return True, fn(access_token=tok) or {}, ''
            except Exception as exc:
                return False, {'http_status': getattr(exc, 'status', 0)}, str(exc)

        data_ok, channel_info, data_err = _probe_data_api(token)
        if data_ok is False and channel_info.get('http_status') == 401 and callable(get_token):
            try:
                refreshed = get_token(now=ts, force_refresh=True)
            except Exception as exc:
                refreshed = None
                data_err = str(exc)
            if not refreshed:
                self.store.set_kv(AUTH_PROFILE_KV_KEY, {
                    'status': 'invalid',
                    'checked_at': ts,
                    'error': 'Session rejected by Google (401). Sign in again.',
                })
                self.sync_auth_settings(now=ts)
                return self.get_auth_summary(now=ts)
            token = refreshed
            data_ok, channel_info, data_err = _probe_data_api(token)

        tv_ok = False
        tv_info = {}
        tv_err = ''
        tv_fn = getattr(self.client, 'get_account_info', None)
        if callable(tv_fn):
            try:
                tv_info = tv_fn(access_token=token) or {}
                tv_ok = True
            except Exception as exc:
                tv_err = str(exc)
                if '401' in tv_err and callable(get_token):
                    try:
                        refreshed = get_token(now=ts, force_refresh=True)
                    except Exception:
                        refreshed = None
                    if not refreshed:
                        self.store.set_kv(AUTH_PROFILE_KV_KEY, {
                            'status': 'invalid',
                            'checked_at': ts,
                            'error': 'Session rejected by YouTube (401). Sign in again.',
                        })
                        self.sync_auth_settings(now=ts)
                        return self.get_auth_summary(now=ts)
                    token = refreshed
                    try:
                        tv_info = tv_fn(access_token=token) or {}
                        tv_ok = True
                        tv_err = ''
                    except Exception as exc2:
                        tv_err = str(exc2)

        if data_ok is None:
            status = 'valid' if tv_ok else 'error'
            err = '' if tv_ok else (tv_err or 'TV verification failed')
        elif data_ok and tv_ok:
            status = 'valid'
            err = ''
        elif tv_ok and not data_ok:
            status = 'partial'
            err = data_err
        elif data_ok and not tv_ok:
            status = 'valid'
            err = tv_err
        else:
            status = 'error'
            err = data_err or tv_err or 'Verification failed'

        account_name = str(tv_info.get('name') or channel_info.get('title') or '').strip()
        account_handle = str(tv_info.get('handle') or channel_info.get('handle') or '').strip()
        premium = str(tv_info.get('premium') or 'unknown') if tv_ok else 'unknown'
        if tv_ok and premium == 'unknown':
            probe_fn = getattr(self.client, 'probe_premium_audio', None)
            if callable(probe_fn):
                try:
                    probed = str(probe_fn(access_token=token) or 'unknown')
                    if probed in ('yes', 'no'):
                        premium = probed
                except Exception:
                    pass

        self.store.set_kv(AUTH_PROFILE_KV_KEY, {
            'status': status,
            'checked_at': ts,
            'account_name': account_name,
            'account_handle': account_handle,
            'channel_id': str(channel_info.get('channel_id') or ''),
            'premium': premium,
            'data_api_ok': data_ok,
            'tv_api_ok': bool(tv_ok),
            'error': err,
        })
        self.sync_auth_settings(now=ts)
        return self.get_auth_summary(now=ts)

    def recheck_premium(self, now=None):
        """Probe 256 kbps access with the known Premium track and store a definitive answer.

        Errors and inconclusive answers change nothing. A stored answer also restarts the verification TTL,
        because the probe used the live session successfully.
        """
        probe_fn = getattr(self.client, 'probe_premium_audio', None)
        if not callable(probe_fn):
            return 'unknown'
        result = str(probe_fn() or 'unknown')
        if result not in ('yes', 'no'):
            return result
        profile = self.store.get_kv(AUTH_PROFILE_KV_KEY)
        if not isinstance(profile, dict) or profile.get('status') not in ('valid', 'partial'):
            return result
        updated = dict(profile, premium=result, checked_at=time.time() if now is None else now)
        self.store.set_kv(AUTH_PROFILE_KV_KEY, updated)
        self.invalidate_auth_summary()
        if profile.get('premium') != result:
            self.sync_auth_settings()
        return result

    def format_account_report(self, summary=None):
        """Format a clear plain-English account and quality report for Kodi textviewer."""
        s = summary or self.get_auth_summary()
        lines = [
            '[B]Account & Authentication[/B]',
            'Status: %s' % s['status_label'],
            'Method & Credentials: %s' % s['method_label'],
        ]
        if s.get('client_id_hint'):
            lines.append('Custom Client ID: %s (Client Secret stored in private 0600 file)' % s['client_id_hint'])
        lines.append('Session Check: %s' % s['validity_label'])
        if s.get('signed_in') and s.get('checked_at'):
            tv_state = 'OK' if s.get('tv_api_ok') else ('Error' if s.get('tv_api_ok') is False else 'Not checked')
            if s.get('data_api_ok') is None:
                lines.append('API Checks: TVHTML5 = %s (built-in TV client)' % tv_state)
            else:
                data_state = 'OK' if s.get('data_api_ok') else 'Error'
                lines.append('API Checks: YouTube Data API v3 = %s · TVHTML5 = %s' % (data_state, tv_state))
        if s.get('error'):
            lines.append('Last Error: %s' % s['error'])
        lines.append('YouTube Premium: %s' % s['premium_label'])
        lines.append('')
        lines.append('[B]Active Playback Quality[/B]')
        lines.append('Current Tier: %s' % s['quality_label'])
        last_stream = s.get('last_stream') or {}
        if last_stream.get('itag'):
            kbps = int(round(float(last_stream.get('bitrate') or 0) / 1000.0))
            lines.append('Last Played Stream: itag %d (%d kbps, %s, %s)' % (
                int(last_stream['itag']), kbps,
                last_stream.get('transport') or 'direct',
                last_stream.get('tier') or 'standard',
            ))
        lines.append('Premium Audio: Opus 256 kbps (itag 774) or AAC 256 kbps (itag 141) via self-contained TVHTML5 SABR when signed in with Premium.')
        lines.append('Standard / Fallback Audio: Opus ~165 kbps (itag 251) or AAC ~131 kbps (itag 140), ad-free.')
        lines.append('Video Streams: Up to 4K60 / HDR10 DASH with SponsorBlock (when video mode is active).')
        lines.append('')
        lines.append('[B]Features Active Now[/B]')
        lines.append('- Catalog search, Charts, New Releases, Moods & Genres, Radio mixes, Synced lyrics')
        lines.append('- Local Favorites, Local Playlists, Local Listen History, Quick Picks, Listen Again')
        lines.append('- Web-Cast remote, LAN multi-room switcher, and DIAL / TV-code casting')
        if s.get('signed_in'):
            lines.append('- Cloud Liked Songs, Library Playlists, Library Albums, and Library Artists')
            lines.append('- Private playlists, Like / Unlike sync, and automatic 256 kbps Premium SABR audio')
        else:
            lines.append('')
            lines.append('[B]Unlocked By Signing In[/B]')
            lines.append('- Automatic 256 kbps YouTube Music Premium audio (Opus 774 / AAC 141) via SABR')
            lines.append('- Cloud Liked Songs, Library Playlists, Library Albums, and Library Artists')
            lines.append('- Private playlists and Like / Unlike sync back to YouTube Music')
        return '\n'.join(lines)

    def format_auth_guide(self, summary=None):
        """Format a side-by-side explanation of Signed-Out vs Google TV OAuth vs Premium."""
        s = summary or self.get_auth_summary()
        lines = [
            'Current State: %s' % s['status_label'],
            'Active Quality: %s' % s['quality_label'],
            '',
            '[B]Signed-Out Mode (Zero Setup)[/B]',
            '- Full YouTube Music catalog: Search, Charts, New Releases, Moods & Genres, Artist All Tracks, and Radio mixes.',
            '- Personal features stored locally on Kodi: Favorites, Local Playlists, Listen History, Quick Picks, and Listen Again.',
            '- Ad-free playback: Opus up to ~165 kbps VBR (itag 251) or AAC ~131 kbps (itag 140), and up to 4K60 / HDR10 DASH music videos.',
            '',
            '[B]Signed-In Mode (Google TV OAuth — One-Scan QR)[/B]',
            '- Scan one QR code on your phone and tap Allow. The TV closes automatically.',
            '- Unlocks automatic 256 kbps YouTube Music Premium audio (Opus itag 774 or AAC itag 141) via YTM4K built-in SABR + QuickJS engine, with automatic fallback to standard audio if unavailable.',
            '- Adds your cloud Liked Songs, Library Playlists, Library Albums, Library Artists & Subscriptions, private playlists, and Like / Unlike sync.',
            '',
            '[B]Optional Custom Google Cloud OAuth Client[/B]',
            '- Not needed for normal sign-in, library access, or 256 kbps Premium playback.',
            '- If you supply a custom Google Cloud TV OAuth Client ID and Secret, publish the OAuth consent screen to "In production" in Google Cloud Console (Google expires "Testing" refresh tokens after 7 days).',
        ]
        return '\n'.join(lines)

    # --- Catalog & Dynamic Home ---

    def _record_counterparts(self, tracks):
        pairs = []
        for track in tracks or ():
            if not isinstance(track, dict) or track.get('is_video'):
                continue
            vid = track.get('video_id') or ''
            counterpart = track.get('video_counterpart_id') or ''
            if valid_video_id(vid) and valid_video_id(counterpart) and vid != counterpart:
                pairs.append((vid, counterpart))
        if pairs:
            batch_fn = getattr(self.store, 'set_music_video_ids', None)
            if callable(batch_fn):
                batch_fn(pairs)
            else:
                for vid, counterpart in pairs:
                    self.store.set_music_video_id(vid, counterpart)

    def get_quick_picks(self, limit=25):
        cached = self.store.cache_get('home:quick_picks')
        if cached is not None:
            return cached[:limit]
        seeds = []
        for entry in self.store.get_history(limit=5):
            if entry.get('video_id') and entry['video_id'] not in seeds:
                seeds.append(entry['video_id'])
            if len(seeds) >= 3:
                break
        if not seeds and self.oauth.is_signed_in():
            try:
                for entry in self.client.get_liked_songs(limit=5):
                    if entry.get('video_id') and entry['video_id'] not in seeds:
                        seeds.append(entry['video_id'])
                    if len(seeds) >= 3:
                        break
            except Exception as exc:
                self._log('Quick picks liked seed failed: %s' % exc)

        def _fetch_seed(seed_id):
            try:
                return list(self.client.get_radio(seed_id, limit=12) or [])
            except Exception as exc:
                self._log('Quick picks radio(%s) failed: %s' % (seed_id, exc))
                return []

        if len(seeds) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(seeds))) as pool:
                seed_batches = list(pool.map(_fetch_seed, seeds))
        elif seeds:
            seed_batches = [_fetch_seed(seeds[0])]
        else:
            seed_batches = []

        picks = []
        seen = set(seeds)
        for batch in seed_batches:
            self._record_counterparts(batch)
            for track in batch:
                vid = track.get('video_id')
                if vid and vid not in seen:
                    seen.add(vid)
                    picks.append(track)

        if not picks:
            try:
                charts = self.get_charts()
                picks = list(charts.get('songs') or [])[:limit]
            except Exception as exc:
                self._log('Quick picks charts fallback failed: %s' % exc)

        if picks:
            self.store.cache_set('home:quick_picks', picks, ttl=HOME_TTL)
        return picks[:limit]

    def get_mood_playlists(self, params):
        key = 'mood_playlists:%s' % str(params or '')
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached
        pls = list(self.client.get_mood_playlists(params) or [])
        if pls:
            self.store.cache_set(key, pls, ttl=CHARTS_TTL)
        return pls

    def get_radio(self, video_id, limit=30):
        key = 'radio:%s' % str(video_id or '')
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached[:limit]
        tracks = list(self.client.get_radio(video_id, limit=max(30, int(limit))) or [])
        if tracks:
            self._record_counterparts(tracks)
            self.store.cache_set(key, tracks, ttl=HOME_TTL)
        return tracks[:limit]

    def get_home(self):
        listen_again = self.store.get_listen_again(limit=20)
        quick_picks = self.get_quick_picks(limit=20)
        try:
            charts = (self.get_charts() or {}).get('songs') or []
        except Exception:
            charts = []
        return {
            'quick_picks': quick_picks,
            'listen_again': listen_again,
            'charts': charts[:20],
        }

    def get_charts(self):
        region = self.get_setting('region', 'US') or 'US'
        key = 'charts:%s' % region
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached
        # Callers render the song chart (the video chart only when no song chart exists).
        data = self.client.get_charts(country=region, videos=False)
        if data and (data.get('songs') or data.get('videos')):
            self.store.cache_set(key, data, ttl=CHARTS_TTL)
        return data

    def get_explore(self):
        cached = self.store.cache_get('explore')
        if cached is not None:
            return cached
        data = self.client.get_explore()
        if data:
            self.store.cache_set('explore', data, ttl=CHARTS_TTL)
        return data

    def search(self, query, filter_type=None):
        cleaned = str(query or '').strip()
        if not cleaned:
            return {'tracks': [], 'albums': [], 'artists': [], 'playlists': [], 'videos': []}
        self.store.add_search(cleaned)
        key = 'search:%s:%s' % (filter_type or 'all', cleaned.lower())
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached
        res = self.client.search(cleaned, filter_type=filter_type, limit=40)
        self.store.cache_set(key, res, ttl=HOME_TTL)
        return res

    def _merge_with_favorites(self, cloud_tracks, limit):
        tracks = []
        seen = set()
        for item in cloud_tracks or []:
            vid = item.get('video_id') if isinstance(item, dict) else ''
            if vid and vid not in seen:
                seen.add(vid)
                tracks.append(item)
                if len(tracks) >= limit:
                    return tracks
        for item in self.store.get_favorites(limit=500):
            vid = item.get('video_id')
            if vid and vid not in seen:
                seen.add(vid)
                tracks.append(item)
                if len(tracks) >= limit:
                    return tracks
        return tracks

    def get_liked_songs_cached(self, limit=LIKED_FULL_LIMIT, now=None):
        """Return (tracks, needs_refresh) from SQLite immediately, or bootstrap page 1 on cold start."""
        if not self.oauth.is_signed_in():
            return self._merge_with_favorites([], limit), False

        entry, is_fresh = self.store.cache_get_stale('lib:liked', now=now)
        if isinstance(entry, dict) and isinstance(entry.get('tracks'), list):
            complete = bool(entry.get('complete', True))
            needs_refresh = (not is_fresh) or (not complete)
            return self._merge_with_favorites(entry['tracks'], limit), needs_refresh

        cloud = []
        complete = False
        try:
            raw = self.client.get_liked_songs(limit=LIKED_COLD_LIMIT) or []
            cloud = [t for t in (normalize_track(x) for x in raw) if t is not None]
            complete = len(raw) < LIKED_COLD_LIMIT
            self.store.cache_set(
                'lib:liked',
                {'tracks': cloud, 'complete': complete},
                ttl=LIBRARY_TTL if complete else 60,
                now=now,
            )
        except Exception as exc:
            self._log('Library liked songs failed: %s' % exc)
        return self._merge_with_favorites(cloud, limit), (not complete)

    def _get_library_collection_cached(self, key, fetch_fn, limit=LIBRARY_COLLECTION_LIMIT, now=None):
        if not self.oauth.is_signed_in():
            return [], False
        entry, is_fresh = self.store.cache_get_stale(key, now=now)
        if isinstance(entry, list):
            return entry[:limit], (not is_fresh)
        items = []
        try:
            items = list(fetch_fn(limit=limit) or [])
            self.store.cache_set(key, items, ttl=LIBRARY_TTL, now=now)
        except Exception as exc:
            self._log('Library %s failed: %s' % (key, exc))
        return items[:limit], False

    def get_library_playlists_cached(self, limit=LIBRARY_COLLECTION_LIMIT, now=None):
        cloud, needs_refresh = self._get_library_collection_cached(
            'lib:playlists', self.client.get_library_playlists, limit=limit, now=now,
        )
        return list(cloud) + list(self.store.list_local_playlists()), needs_refresh

    def get_library_albums_cached(self, limit=LIBRARY_COLLECTION_LIMIT, now=None):
        return self._get_library_collection_cached(
            'lib:albums', self.client.get_library_albums, limit=limit, now=now,
        )

    def get_library_artists_cached(self, limit=LIBRARY_COLLECTION_LIMIT, now=None):
        return self._get_library_collection_cached(
            'lib:artists', self.client.get_library_artists, limit=limit, now=now,
        )

    def patch_liked_cache(self, video_id, liked=True, track=None, now=None):
        """Optimistically patch cached lib:liked after Like/Unlike without re-downloading 5,000 tracks."""
        if not valid_video_id(str(video_id or '')):
            return False
        entry, _ = self.store.cache_get_stale('lib:liked', now=now)
        if not isinstance(entry, dict) or not isinstance(entry.get('tracks'), list):
            return False
        existing = [
            item for item in entry['tracks']
            if isinstance(item, dict) and item.get('video_id') != video_id
        ]
        if liked:
            norm = normalize_track(track or {'video_id': video_id, 'title': video_id})
            if norm is not None:
                existing.insert(0, norm)
        updated = dict(entry)
        updated['tracks'] = existing[:LIKED_FULL_LIMIT]
        self.store.cache_set('lib:liked', updated, ttl=LIBRARY_TTL, now=now)
        return True

    def sync_library(self, force=False, keys=None, now=None):
        """Sync targeted (or all) signed-in library/catalog keys into SQLite cache.

        A request that arrives while another sync runs is queued, and the running sync processes it next.
        """
        request = (tuple(keys) if keys else None, bool(force))
        with self._refresh_lock:
            if request not in self._sync_queue:
                self._sync_queue.append(request)
        counts = {}
        while self._lib_sync_lock.acquire(blocking=False):
            try:
                while True:
                    with self._refresh_lock:
                        if not self._sync_queue:
                            break
                        req_keys, req_force = self._sync_queue.pop(0)
                    counts.update(self._sync_library_once(req_force, req_keys, now))
            finally:
                self._lib_sync_lock.release()
            # A request queued after the last check but before the release found the lock still held.
            with self._refresh_lock:
                if not self._sync_queue:
                    break
        return counts

    def _sync_library_once(self, force, keys, now):
        counts = {}
        ts = time.time() if now is None else now
        all_lib_keys = ('lib:liked', 'lib:playlists', 'lib:albums', 'lib:artists')
        target_keys = tuple(keys) if keys else all_lib_keys
        if self.oauth.is_signed_in():
            chains = [key for key in all_lib_keys if key in target_keys]
            if len(chains) > 1:
                get_token = getattr(self.oauth, 'get_access_token', None)
                if callable(get_token):
                    # Refresh an expired token once here instead of once per parallel chain.
                    try:
                        get_token()
                    except Exception:
                        pass
            # The chains wait mostly on the network, so parallel chains overlap the waits.
            # Every thread uses a separate SQLite connection.
            results = {}

            def _run(key):
                try:
                    results[key] = self._sync_library_key(key, force, ts)
                except Exception as exc:
                    self._log('Background %s sync failed: %s' % (key, exc))

            workers = [threading.Thread(target=_run, args=(key,), name='ytm4k-lib-sync-%s' % key[4:], daemon=True)
                       for key in chains[1:]]
            for worker in workers:
                worker.start()
            if chains:
                _run(chains[0])
            for worker in workers:
                worker.join()
            for key in chains:
                counts.update(results.get(key) or {})

        for key in target_keys:
            if key in all_lib_keys or not isinstance(key, str):
                continue
            if key.startswith('playlist:'):
                pid = key[len('playlist:'):]
                if pid and not pid.startswith('LOCAL_'):
                    _cur, cur_fresh = self.store.cache_get_stale(key, now=ts)
                    if force or not cur_fresh:
                        try:
                            data = self.client.get_playlist(pid, limit=PLAYLIST_TRACK_LIMIT)
                            if isinstance(data, dict):
                                self.store.cache_set(key, data, ttl=HOME_TTL, now=ts)
                                counts[key] = len(data.get('tracks') or [])
                        except Exception as exc:
                            self._log('Background %s sync failed: %s' % (key, exc))
            elif key.startswith('album:'):
                bid = key[len('album:'):]
                if bid:
                    _cur, cur_fresh = self.store.cache_get_stale(key, now=ts)
                    if force or not cur_fresh:
                        try:
                            data = self.client.get_album(bid)
                            if isinstance(data, dict):
                                self.store.cache_set(key, data, ttl=CATALOG_TTL, now=ts)
                                counts[key] = len(data.get('tracks') or [])
                        except Exception as exc:
                            self._log('Background %s sync failed: %s' % (key, exc))
            elif key.startswith('artist:'):
                cid = key[len('artist:'):]
                if cid:
                    _cur, cur_fresh = self.store.cache_get_stale(key, now=ts)
                    if force or not cur_fresh:
                        try:
                            data = self.client.get_artist(cid)
                            if isinstance(data, dict):
                                self.store.cache_set(key, data, ttl=CATALOG_TTL, now=ts)
                                counts[key] = 1
                        except Exception as exc:
                            self._log('Background %s sync failed: %s' % (key, exc))
        return counts

    def _sync_library_key(self, key, force, ts):
        """Sync one signed-in library list (lib:liked, lib:playlists, lib:albums, lib:artists); return counts."""
        counts = {}
        if key == 'lib:liked':
            entry, is_fresh = self.store.cache_get_stale('lib:liked', now=ts)
            need_liked = force or (not is_fresh) or (not isinstance(entry, dict)) or (not entry.get('complete'))
            if need_liked and callable(getattr(self.client, 'get_liked_songs', None)):
                try:
                    cached_tracks = entry.get('tracks') if isinstance(entry, dict) and isinstance(entry.get('tracks'), list) else []
                    full_at = float(entry.get('full_synced_at') or 0.0) if isinstance(entry, dict) else 0.0
                    use_delta = (
                        (not force)
                        and bool(isinstance(entry, dict) and entry.get('complete'))
                        and bool(cached_tracks)
                        and full_at > 0.0
                        and (ts - full_at) < LIKED_FULL_RECONCILE_TTL
                    )
                    if use_delta:
                        known_ids = frozenset(
                            item['video_id'] for item in cached_tracks
                            if isinstance(item, dict) and item.get('video_id')
                        )
                        try:
                            raw = self.client.get_liked_songs(limit=LIKED_FULL_LIMIT, stop_ids=known_ids) or []
                        except TypeError:
                            raw = self.client.get_liked_songs(limit=LIKED_FULL_LIMIT) or []
                            use_delta = False
                    else:
                        raw = self.client.get_liked_songs(limit=LIKED_FULL_LIMIT) or []
                    norm = [t for t in (normalize_track(x) for x in raw) if t is not None]
                    if use_delta:
                        # The fetched pages end at the deepest cached track they returned. A cached track above that
                        # boundary which the server no longer returns was unliked; older cached tracks lie beyond
                        # the fetched span. Without overlap the fetch reached the end of the list (or the limit).
                        # An empty reply keeps the cached list.
                        boundary = -1
                        if norm:
                            positions = {}
                            for pos, old_track in enumerate(cached_tracks):
                                vid = old_track.get('video_id') if isinstance(old_track, dict) else ''
                                if vid and vid not in positions:
                                    positions[vid] = pos
                            boundary = next(
                                (positions[t['video_id']] for t in reversed(norm) if t['video_id'] in positions),
                                len(cached_tracks),
                            )
                        seen_ids = set(t['video_id'] for t in norm)
                        merged = list(norm)
                        for old_track in cached_tracks[boundary + 1:]:
                            vid = old_track.get('video_id') if isinstance(old_track, dict) else ''
                            if vid and vid not in seen_ids:
                                seen_ids.add(vid)
                                merged.append(old_track)
                                if len(merged) >= LIKED_FULL_LIMIT:
                                    break
                        payload = {'tracks': merged, 'complete': True, 'full_synced_at': full_at}
                        counts['liked'] = len(merged)
                    else:
                        payload = {'tracks': norm, 'complete': True, 'full_synced_at': ts}
                        counts['liked'] = len(norm)
                    self.store.cache_set('lib:liked', payload, ttl=LIBRARY_TTL, now=ts)
                except Exception as exc:
                    self._log('Background liked songs sync failed: %s' % exc)
            return counts
        attr = {
            'lib:playlists': 'get_library_playlists',
            'lib:albums': 'get_library_albums',
            'lib:artists': 'get_library_artists',
        }[key]
        fn = getattr(self.client, attr, None)
        if not callable(fn):
            return counts
        cur, cur_fresh = self.store.cache_get_stale(key, now=ts)
        if force or (not cur_fresh) or (not isinstance(cur, list)):
            try:
                items = list(fn(limit=LIBRARY_COLLECTION_LIMIT) or [])
                self.store.cache_set(key, items, ttl=LIBRARY_TTL, now=ts)
                counts[key] = len(items)
            except Exception as exc:
                self._log('Background %s sync failed: %s' % (key, exc))
        return counts

    def get_library(self):
        out = {
            'signed_in': self.oauth.is_signed_in(),
            'liked_songs': [],
            'playlists': self.store.list_local_playlists(),
            'albums': [],
            'artists': [],
            'favorites': self.store.get_favorites(limit=100),
            'history': self.store.get_history(limit=100),
        }
        if self.oauth.is_signed_in():
            liked, _ = self.get_liked_songs_cached(limit=LIKED_FULL_LIMIT)
            out['liked_songs'] = liked
            pls, _ = self.get_library_playlists_cached(limit=LIBRARY_COLLECTION_LIMIT)
            out['playlists'] = pls
            albums, _ = self.get_library_albums_cached(limit=LIBRARY_COLLECTION_LIMIT)
            out['albums'] = albums
            artists, _ = self.get_library_artists_cached(limit=LIBRARY_COLLECTION_LIMIT)
            out['artists'] = artists
        return out

    def _refresh_catalog_async(self, key, fetch_fn, ttl):
        with self._refresh_lock:
            if key in self._refreshing_keys:
                return
            self._refreshing_keys.add(key)

        def _worker():
            try:
                data = fetch_fn()
                # A successful reply is valid data, also an emptied playlist; only a failure keeps the old entry.
                if isinstance(data, dict):
                    self.store.cache_set(key, data, ttl=ttl)
            except Exception as exc:
                self._log('Background refresh %s failed: %s' % (key, exc))
            finally:
                with self._refresh_lock:
                    self._refreshing_keys.discard(key)

        threading.Thread(target=_worker, name='ytm4k-swr-%s' % key[:24], daemon=True).start()

    def _get_catalog_cached(self, key, fetch_fn, ttl, now=None):
        """Return (data, needs_refresh): cache up to CATALOG_STALE_MAX_AGE past expiry, else a live fetch."""
        cached, is_fresh = self.store.cache_get_stale(key, now=now, max_stale=CATALOG_STALE_MAX_AGE)
        if cached is not None:
            return cached, (not is_fresh)
        try:
            data = fetch_fn()
        except Exception as exc:
            # Offline: an old entry is better than an error page.
            stale, _ = self.store.cache_get_stale(key, now=now)
            if stale is None:
                raise
            self._log('Live refresh %s failed, showing cached data: %s' % (key, exc))
            return stale, True
        if isinstance(data, dict):
            self.store.cache_set(key, data, ttl=ttl, now=now)
        return data, False

    def get_playlist_cached(self, playlist_id, now=None):
        """Return (data, needs_refresh) using stale-while-revalidate for cloud playlists."""
        pid = str(playlist_id or '').strip()
        if not pid:
            raise ValueError('playlist id is required')
        if pid.startswith('LOCAL_'):
            items = self.store.get_local_playlist_items(pid)
            pl = next((p for p in self.store.list_local_playlists() if p['id'] == pid), {'id': pid, 'title': pid})
            return {'playlist': pl, 'tracks': items}, False
        return self._get_catalog_cached(
            'playlist:%s' % pid, lambda: self.client.get_playlist(pid, limit=PLAYLIST_TRACK_LIMIT), HOME_TTL, now=now,
        )

    def get_playlist(self, playlist_id):
        data, needs_refresh = self.get_playlist_cached(playlist_id)
        if needs_refresh:
            pid = str(playlist_id or '').strip()
            self._refresh_catalog_async(
                'playlist:%s' % pid,
                lambda: self.client.get_playlist(pid, limit=PLAYLIST_TRACK_LIMIT),
                HOME_TTL,
            )
        return data

    def get_album_cached(self, browse_id, now=None):
        """Return (data, needs_refresh) using stale-while-revalidate for albums."""
        bid = str(browse_id or '').strip()
        if not bid:
            raise ValueError('album id is required')
        return self._get_catalog_cached('album:%s' % bid, lambda: self.client.get_album(bid), CATALOG_TTL, now=now)

    def get_album(self, browse_id):
        data, needs_refresh = self.get_album_cached(browse_id)
        if needs_refresh:
            bid = str(browse_id or '').strip()
            self._refresh_catalog_async('album:%s' % bid, lambda: self.client.get_album(bid), CATALOG_TTL)
        return data

    def get_artist_cached(self, channel_id, now=None):
        """Return (data, needs_refresh) using stale-while-revalidate for artists."""
        cid = str(channel_id or '').strip()
        if not cid:
            raise ValueError('artist id is required')
        return self._get_catalog_cached('artist:%s' % cid, lambda: self.client.get_artist(cid), CATALOG_TTL, now=now)

    def get_artist(self, channel_id):
        data, needs_refresh = self.get_artist_cached(channel_id)
        if needs_refresh:
            cid = str(channel_id or '').strip()
            self._refresh_catalog_async('artist:%s' % cid, lambda: self.client.get_artist(cid), CATALOG_TTL)
        return data

    def get_lyrics(self, title='', artist='', album='', duration=0):
        import lyrics as lyrics_mod
        if not title:
            st = self.get_status()
            title = st.get('title') or ''
            artist = artist or st.get('artist') or ''
            album = album or st.get('album') or ''
            duration = duration or int(st.get('duration') or 0)
        if not title:
            return {'synced': '', 'plain': '', 'source': 'none'}
        return lyrics_mod.fetch_lyrics(title, artist, album=album, duration=duration, store=self.store)

    # --- Queue & Playback Actions ---

    def get_queue(self):
        return kodi_bridge.get_queue_items(self.xbmc, playback_mode=self.playback_mode())

    def tracks_for_ids(self, video_ids):
        """Return normalized tracks with full metadata, in the order of video_ids."""
        try:
            found = self.client.get_tracks(video_ids)
        except Exception as exc:
            self._log('Track metadata lookup failed: %s' % exc)
            found = {}
        if found:
            self._record_counterparts(found.values())
        return [found.get(v) or normalize_track({'video_id': v, 'title': v}) for v in video_ids]

    def play_video_id(self, video_id, mode_override=''):
        if not valid_video_id(video_id):
            raise ValueError('Invalid video_id')
        ok = kodi_bridge.play_tracks_fast(
            self.xbmc,
            self.xbmcgui,
            self.tracks_for_ids([video_id]),
            start_index=0,
            playback_mode=self.playback_mode(),
            mode_override=mode_override,
        )
        return {'ok': ok, 'video_id': video_id}

    def play_playlist(self, playlist_id, start_index=0, mode_override=''):
        data = self.get_playlist(playlist_id)
        tracks = data.get('tracks') or []
        if not tracks:
            raise ValueError('Playlist contains no playable tracks')
        ok = kodi_bridge.play_tracks_fast(
            self.xbmc,
            self.xbmcgui,
            tracks,
            start_index=start_index,
            playback_mode=self.playback_mode(),
            mode_override=mode_override,
        )
        return {'ok': ok, 'playlist_id': playlist_id, 'count': len(tracks)}

    def play_request(self, data):
        mode_override = str(data.get('mode') or '')
        if data.get('tracks') and isinstance(data['tracks'], list):
            start_idx = int(data.get('start_index') or 0)
            # Web-Cast input is untrusted: kodi_bridge trusts dicts tagged type=track as already normalized.
            tracks = [t for t in (normalize_track(x) for x in data['tracks']) if t is not None]
            ok = kodi_bridge.play_tracks_fast(
                self.xbmc,
                self.xbmcgui,
                tracks,
                start_index=start_idx,
                playback_mode=self.playback_mode(),
                mode_override=mode_override,
            )
            return {'ok': ok, 'count': len(tracks)}
        if data.get('playlist_id'):
            return self.play_playlist(data['playlist_id'], start_index=int(data.get('start_index') or 0), mode_override=mode_override)
        track = data.get('track')
        if isinstance(track, dict):
            norm = normalize_track(track)
            if norm is None:
                raise ValueError('Invalid track payload')
            ok = kodi_bridge.play_tracks_fast(
                self.xbmc,
                self.xbmcgui,
                [norm],
                start_index=0,
                playback_mode=self.playback_mode(),
                mode_override=mode_override,
            )
            return {'ok': ok, 'video_id': norm['video_id']}
        vid = str(data.get('video_id') or '').strip()
        if valid_video_id(vid):
            return self.play_video_id(vid, mode_override=mode_override)
        raise ValueError('Provide track, tracks, video_id, or playlist_id')

    def queue_add(self, data, play_next=False):
        tracks = []
        if isinstance(data.get('tracks'), list):
            tracks = data['tracks']
        elif isinstance(data.get('track'), dict):
            tracks = [data['track']]
        elif valid_video_id(str(data.get('video_id') or '')):
            if data.get('title'):
                tracks = [{'video_id': data['video_id'], 'title': data['title']}]
            else:
                tracks = self.tracks_for_ids([data['video_id']])
        count = kodi_bridge.queue_tracks(
            self.xbmc,
            self.xbmcgui,
            [t for t in (normalize_track(x) for x in tracks) if t is not None],
            play_next=play_next,
            playback_mode=self.playback_mode(),
        )
        return {'ok': count > 0, 'added': count}

    def queue_remove(self, index):
        if index < 0:
            raise ValueError('Invalid queue index')
        kodi_bridge.remove_queue_item(self.xbmc, index, playback_mode=self.playback_mode())
        return {'ok': True}

    def queue_clear(self):
        kodi_bridge.clear_queue(self.xbmc, playback_mode=self.playback_mode())
        return {'ok': True}

    def transport(self, data):
        action = str(data.get('action') or '')
        return kodi_bridge.execute_transport(
            self.xbmc,
            action,
            seconds=data.get('seconds'),
            level=data.get('level'),
            muted=data.get('muted'),
        )

    def set_playback_mode(self, mode, reopen=True, hand_off=None):
        old_mode = self.playback_mode()
        new_mode = normalize_playback_mode(mode)
        self.set_setting('playback_mode', new_mode)
        self.sync_auth_settings()
        if self.home_win is not None:
            self.home_win.setProperty('YTM4K.PlaybackMode', new_mode)
        if reopen:
            st = kodi_bridge.get_playback_state(self.xbmc, self.home_win)
            if st.get('playing') and valid_video_id(st.get('video_id') or ''):
                existing = kodi_bridge.get_queue_items(self.xbmc, playback_mode=old_mode, start=0, limit=500)
                q_idx = int(st.get('queue_index') or 0)
                resume_pos = float(st.get('position') or 0.0)
                tracks = [t for t in existing if valid_video_id(t.get('video_id') or '')]
                if not tracks or q_idx >= len(tracks):
                    tracks = [normalize_track({
                        'video_id': st['video_id'],
                        'title': st.get('title') or st['video_id'],
                        'artist': st.get('artist') or '',
                        'album': st.get('album') or '',
                        'thumbnail': st.get('thumbnail') or '',
                        'duration': int(st.get('duration') or 0),
                    })]
                    q_idx = 0
                kodi_bridge.play_tracks_fast(
                    self.xbmc,
                    self.xbmcgui,
                    tracks,
                    start_index=q_idx,
                    playback_mode=new_mode,
                    hand_off=hand_off,
                )
                if resume_pos >= 2.0:
                    kodi_bridge.execute_transport(self.xbmc, 'seek', seconds=resume_pos)
        return {'ok': True, 'playback_mode': new_mode}

    def toggle_playback_mode(self, reopen=True, hand_off=None):
        current = self.playback_mode()
        nxt = 'video_when_available' if current == 'audio_only' else 'audio_only'
        return self.set_playback_mode(nxt, reopen=reopen, hand_off=hand_off)

    def toggle_like(self, data=None):
        data = data or {}
        st = self.get_status()
        vid = str(data.get('video_id') or st.get('video_id') or '').strip()
        if not valid_video_id(vid):
            raise ValueError('No active track to like')
        currently_liked = self.store.is_favorite(vid)
        new_state = not currently_liked
        track = None
        if new_state:
            track = data.get('track') or {
                'video_id': vid,
                'title': st.get('title') or vid,
                'artist': st.get('artist') or '',
                'album': st.get('album') or '',
                'thumbnail': st.get('thumbnail') or '',
                'duration': int(st.get('duration') or 0),
            }
            self.store.add_favorite(track)
        else:
            self.store.remove_favorite(vid)

        cloud_synced = False
        if self.oauth.is_signed_in():
            try:
                cloud_synced = bool(self.client.rate_song(vid, 'LIKE' if new_state else 'INDIFFERENT'))
                if cloud_synced:
                    self.patch_liked_cache(vid, liked=new_state, track=track)
            except Exception as exc:
                self._log('OAuth rate_song failed: %s' % exc)
        if self.home_win is not None and st.get('video_id') == vid:
            self.home_win.setProperty('YTM4K.CurrentTrackLiked', 'true' if new_state else '')
        return {'ok': True, 'video_id': vid, 'liked': new_state, 'cloud_synced': cloud_synced}

    # --- Lounge Command Bridge ---

    def handle_lounge_command(self, name, payload):
        payload = payload or {}
        if name == 'setPlaylist':
            vid = str(payload.get('videoId') or '').strip()
            vids_raw = str(payload.get('videoIds') or '').strip()
            list_id = str(payload.get('listId') or '').strip()
            start_idx = int(payload.get('currentIndex') or 0) if str(payload.get('currentIndex') or '').isdigit() else 0
            if vids_raw:
                vid_list = [v.strip() for v in vids_raw.split(',') if valid_video_id(v.strip())]
                if vid_list:
                    kodi_bridge.play_tracks_fast(
                        self.xbmc, self.xbmcgui, self.tracks_for_ids(vid_list),
                        start_index=start_idx, playback_mode=self.playback_mode()
                    )
                    return
            if valid_video_id(vid):
                self.play_video_id(vid)
            elif list_id:
                self.play_playlist(list_id, start_index=start_idx)
        elif name == 'addVideo':
            vid = str(payload.get('videoId') or '').strip()
            if valid_video_id(vid):
                self.queue_add({'video_id': vid}, play_next=False)
        elif name == 'insertVideo':
            vid = str(payload.get('videoId') or '').strip()
            if valid_video_id(vid):
                self.queue_add({'video_id': vid}, play_next=True)
        elif name == 'clearPlaylist':
            self.queue_clear()
        elif name == 'play':
            self.transport({'action': 'play'})
        elif name == 'pause':
            self.transport({'action': 'pause'})
        elif name == 'stopVideo':
            self.transport({'action': 'stop'})
        elif name == 'next':
            self.transport({'action': 'next'})
        elif name == 'previous':
            self.transport({'action': 'previous'})
        elif name == 'seekTo' and payload.get('newTime') is not None:
            self.transport({'action': 'seek', 'seconds': float(payload['newTime'])})
        elif name == 'setVolume':
            result = {}
            raw_vol = payload.get('volume')
            raw_delta = payload.get('delta')
            raw_muted = payload.get('muted')
            if raw_vol is not None:
                vol_res = self.transport({'action': 'volume', 'level': int(round(float(raw_vol)))})
                if isinstance(vol_res, dict) and 'volume' in vol_res:
                    result['volume'] = int(vol_res['volume'])
            elif raw_delta is not None:
                cur_vol, _cur_muted = kodi_bridge.get_volume_state(self.xbmc)
                target = max(0, min(100, cur_vol + int(round(float(raw_delta)))))
                vol_res = self.transport({'action': 'volume', 'level': target})
                if isinstance(vol_res, dict) and 'volume' in vol_res:
                    result['volume'] = int(vol_res['volume'])
            if raw_muted is not None:
                if isinstance(raw_muted, str):
                    muted_bool = raw_muted.strip().lower() == 'true'
                else:
                    muted_bool = bool(raw_muted)
                mute_res = self.transport({'action': 'mute', 'muted': muted_bool})
                if isinstance(mute_res, dict) and 'muted' in mute_res:
                    result['muted'] = bool(mute_res['muted'])
            return result

    # --- Setup / OAuth Actions ---

    def verify_setup_pin(self, pin):
        expected = self.store.get_or_create_setup_pin()
        return bool(pin) and str(pin).strip() == expected

    def save_oauth_client(self, client_id, client_secret):
        if not client_id or not client_secret:
            raise ValueError('Both client_id and client_secret are required')
        creds = self.store.load_oauth()
        creds['client_id'] = client_id
        creds['client_secret'] = client_secret
        self.store.save_oauth(creds)
        self.store.delete_kv(AUTH_PROFILE_KV_KEY)
        # Never write client_secret into Kodi's non-0600 settings.xml.
        self.set_setting('oauth_client_id', client_id)
        self.set_setting('oauth_client_secret', '')
        self.oauth._client_id = client_id
        self.oauth._client_secret = client_secret
        self.sync_auth_settings()
        return {'ok': True, 'oauth_configured': True}

    def clear_oauth_credentials(self):
        self.store.clear_oauth()
        self.store.delete_kv(AUTH_PROFILE_KV_KEY)
        self.store.cache_delete('home:')
        self.store.cache_delete('lib:')
        self.set_setting('oauth_client_id', '')
        self.set_setting('oauth_client_secret', '')
        if hasattr(self.oauth, '_client_id'):
            self.oauth._client_id = ''
        if hasattr(self.oauth, '_client_secret'):
            self.oauth._client_secret = ''
        self.sync_auth_settings()
        return {'ok': True, 'oauth_configured': False, 'signed_in': False}

    def start_oauth_device_flow(self):
        return self.oauth.start_device_flow()

    def poll_oauth_device_flow(self, device_code):
        if not device_code:
            raise ValueError('device_code is required')
        res = self.oauth.poll_device_token(device_code)
        status = res.get('status') or 'pending'
        if status == 'ok':
            self.store.cache_delete('home:')
            try:
                self.verify_account()
            except Exception as exc:
                self._log('Post-sign-in account verify failed: %s' % exc)
                self.sync_auth_settings()
        # Never expose access_token or refresh_token over LAN HTTP.
        return {'status': status}

    def sign_out_oauth(self):
        self.oauth.sign_out()
        self.store.delete_kv(AUTH_PROFILE_KV_KEY)
        self.store.cache_delete('home:')
        self.store.cache_delete('lib:')
        self.sync_auth_settings()
        return {'ok': True, 'signed_in': False}

    def update_settings(self, data):
        if data.get('room_name'):
            self.set_setting('room_name', str(data['room_name']).strip()[:64])
        if data.get('playback_mode'):
            self.set_playback_mode(data['playback_mode'], reopen=False)
        if data.get('audio_codec') in ('opus', 'aac'):
            self.set_setting('audio_codec', data['audio_codec'])
        self.sync_auth_settings()
        return self.get_setup_status()
