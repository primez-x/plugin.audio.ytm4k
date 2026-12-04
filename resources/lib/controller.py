# -*- coding: utf-8 -*-
"""
    YTM4K - Shared runtime controller used by Web-Cast, Lounge, and Service.

    Connects Store, OAuthManager, YTMClient, Lyrics, and KodiBridge behind
    a single thread-safe API so Web-Cast HTTP endpoints and YouTube Lounge
    commands behave identically to Kodi UI actions.

    SPDX-License-Identifier: GPL-2.0-only
"""

import threading
import time

import kodi_bridge
import lyrics as lyrics_mod
from models import (
    normalize_playback_mode,
    normalize_track,
    valid_video_id,
)


HOME_TTL = 900
LIBRARY_TTL = 900
CHARTS_TTL = 6 * 3600
CATALOG_TTL = 3600
AUTH_VERIFY_TTL = 6 * 3600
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

    def _quality_label(self, signed_in=False, premium='none'):
        codec = str(self.get_setting('audio_codec', 'opus') or 'opus').lower()
        mode = self.playback_mode()
        hdr = str(self.get_setting('hdr', 'auto') or 'auto').lower()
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

    def record_resolved_stream(self, video_id, info):
        """Persist last resolved audio stream metadata and update Home properties."""
        if not isinstance(info, dict):
            return
        payload = {
            'video_id': str(video_id or ''),
            'itag': int(info.get('itag') or 0),
            'bitrate': int(info.get('bitrate') or 0),
            'mime': str(info.get('mime') or ''),
            'transport': str(info.get('transport') or 'direct'),
            'tier': str(info.get('tier') or 'standard'),
            'updated_at': time.time(),
        }
        self.store.set_kv('last_audio_stream', payload)
        if self.home_win is not None:
            self.home_win.setProperty('YTM4K.StreamItag', str(payload['itag']) if payload['itag'] else '')
            self.home_win.setProperty('YTM4K.StreamBitrate', str(payload['bitrate']) if payload['bitrate'] else '')
            self.home_win.setProperty('YTM4K.StreamTier', payload['tier'])
        self.sync_auth_settings()

    def get_auth_summary(self, now=None):
        """Build a non-secret summary of sign-in state, credentials, validity, Premium, and quality."""
        signed_in = self._oauth_signed_in(now=now)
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

        quality_label = self._quality_label(signed_in=signed_in, premium=premium)
        last_stream = self.store.get_kv('last_audio_stream')
        if not isinstance(last_stream, dict):
            last_stream = {}

        return {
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

        picks = []
        seen = set(seeds)
        for seed_id in seeds:
            try:
                for track in self.client.get_radio(seed_id, limit=12):
                    vid = track.get('video_id')
                    if vid and vid not in seen:
                        seen.add(vid)
                        picks.append(track)
            except Exception as exc:
                self._log('Quick picks radio(%s) failed: %s' % (seed_id, exc))

        if not picks:
            try:
                charts = self.get_charts()
                picks = list(charts.get('songs') or [])[:limit]
            except Exception as exc:
                self._log('Quick picks charts fallback failed: %s' % exc)

        if picks:
            self.store.cache_set('home:quick_picks', picks, ttl=HOME_TTL)
        return picks[:limit]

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
        data = self.client.get_charts(country=region)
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

    def sync_library(self, force=False, now=None):
        """Sync full signed-in Liked Songs and cloud collections into SQLite cache."""
        if not self.oauth.is_signed_in():
            return {}
        if not self._lib_sync_lock.acquire(blocking=False):
            return {}
        counts = {}
        try:
            entry, is_fresh = self.store.cache_get_stale('lib:liked', now=now)
            need_liked = force or (not is_fresh) or (not isinstance(entry, dict)) or (not entry.get('complete'))
            if need_liked and callable(getattr(self.client, 'get_liked_songs', None)):
                try:
                    raw = self.client.get_liked_songs(limit=LIKED_FULL_LIMIT) or []
                    norm = [t for t in (normalize_track(x) for x in raw) if t is not None]
                    self.store.cache_set('lib:liked', {'tracks': norm, 'complete': True}, ttl=LIBRARY_TTL, now=now)
                    counts['liked'] = len(norm)
                except Exception as exc:
                    self._log('Background liked songs sync failed: %s' % exc)

            for key, attr in (
                ('lib:playlists', 'get_library_playlists'),
                ('lib:albums', 'get_library_albums'),
                ('lib:artists', 'get_library_artists'),
            ):
                fn = getattr(self.client, attr, None)
                if not callable(fn):
                    continue
                cur, cur_fresh = self.store.cache_get_stale(key, now=now)
                if force or (not cur_fresh) or (not isinstance(cur, list)):
                    try:
                        items = list(fn(limit=LIBRARY_COLLECTION_LIMIT) or [])
                        self.store.cache_set(key, items, ttl=LIBRARY_TTL, now=now)
                        counts[key] = len(items)
                    except Exception as exc:
                        self._log('Background %s sync failed: %s' % (key, exc))
        finally:
            self._lib_sync_lock.release()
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

    def get_playlist(self, playlist_id):
        pid = str(playlist_id or '').strip()
        if not pid:
            raise ValueError('playlist id is required')
        if pid.startswith('LOCAL_'):
            items = self.store.get_local_playlist_items(pid)
            pl = next((p for p in self.store.list_local_playlists() if p['id'] == pid), {'id': pid, 'title': pid})
            return {'playlist': pl, 'tracks': items}
        key = 'playlist:%s' % pid
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached
        data = self.client.get_playlist(pid, limit=PLAYLIST_TRACK_LIMIT)
        if data and data.get('tracks'):
            self.store.cache_set(key, data, ttl=HOME_TTL)
        return data

    def get_album(self, browse_id):
        bid = str(browse_id or '').strip()
        if not bid:
            raise ValueError('album id is required')
        key = 'album:%s' % bid
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached
        data = self.client.get_album(bid)
        if data and data.get('tracks'):
            self.store.cache_set(key, data, ttl=CATALOG_TTL)
        return data

    def get_artist(self, channel_id):
        cid = str(channel_id or '').strip()
        if not cid:
            raise ValueError('artist id is required')
        key = 'artist:%s' % cid
        cached = self.store.cache_get(key)
        if cached is not None:
            return cached
        data = self.client.get_artist(cid)
        if data:
            self.store.cache_set(key, data, ttl=CATALOG_TTL)
        return data

    def get_lyrics(self, title='', artist='', album='', duration=0):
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
            ok = kodi_bridge.play_tracks_fast(
                self.xbmc,
                self.xbmcgui,
                data['tracks'],
                start_index=start_idx,
                playback_mode=self.playback_mode(),
                mode_override=mode_override,
            )
            return {'ok': ok, 'count': len(data['tracks'])}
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
            tracks,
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

    def set_playback_mode(self, mode, reopen=True):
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
                )
                if resume_pos >= 2.0:
                    kodi_bridge.execute_transport(self.xbmc, 'seek', seconds=resume_pos)
        return {'ok': True, 'playback_mode': new_mode}

    def toggle_playback_mode(self, reopen=True):
        current = self.playback_mode()
        nxt = 'video_when_available' if current == 'audio_only' else 'audio_only'
        return self.set_playback_mode(nxt, reopen=reopen)

    def toggle_like(self, data=None):
        data = data or {}
        st = self.get_status()
        vid = str(data.get('video_id') or st.get('video_id') or '').strip()
        if not valid_video_id(vid):
            raise ValueError('No active track to like')
        currently_liked = self.store.is_favorite(vid)
        new_state = not currently_liked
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
