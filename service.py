# -*- coding: utf-8 -*-
"""
    YTM4K (YouTube Music for Kodi) - Background service.

    Runs the unified local HTTP server (Web-Cast PWA, /setup, Audio Proxy,
    DASH manifests, DIAL XML), UDP LAN multi-room discovery, YouTube Lounge
    receiver, SSDP DIAL advertiser, SponsorBlock music-video skipper,
    next-track prebuffering, Autoplay radio mix, and skin OSD Home properties.

    Playback, queue, and volume state stay cached in memory and refresh on
    Kodi Monitor notifications or track transitions so idle and steady
    playback generate minimal JSON-RPC and GUI property traffic.

    SPDX-License-Identifier: GPL-2.0-only
"""

import json
import os
import sys
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

_ADDON_PATH = xbmcaddon.Addon().getAddonInfo('path')
_LIB_DIR = os.path.join(_ADDON_PATH, 'resources', 'lib')
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import audio_proxy  # noqa: E402
import controller as ctrl_mod  # noqa: E402
import dash  # noqa: E402
import dial  # noqa: E402
import discovery  # noqa: E402
import http_pool  # noqa: E402
import innertube  # noqa: E402
import js_solver  # noqa: E402
import kodi_bridge  # noqa: E402
import lounge  # noqa: E402
from models import valid_video_id  # noqa: E402
import oauth as oauth_mod  # noqa: E402
import qr  # noqa: E402
import sponsorblock  # noqa: E402
import store as store_mod  # noqa: E402
import webcast  # noqa: E402


ADDON_ID = 'plugin.audio.ytm4k'
PRUNE_INTERVAL = 6 * 3600.0
# While idle, check at this interval for expired QuickJS player metadata and refresh the metadata in the background.
SOLVER_IDLE_CHECK_INTERVAL = 300.0
# Minimum seconds between Premium probes that follow a track without 256 kbps formats.
PREMIUM_PROBE_INTERVAL = 600.0
SSE_PLAYING_PUSH_INTERVAL = 5.0
PREBUFFER_LEAD_SEC = 25.0
AUTOPLAY_LEAD_SEC = 15.0
# Seconds without a YTM4K stream before remotes are told that playback stopped,
# so the short gap between queued tracks does not flash a stopped state.
LOUNGE_IDLE_TICKS = 3


class YTMService(object):
    """Testable background service lifecycle manager."""

    def __init__(
        self,
        addon=None,
        xbmc_mod=xbmc,
        xbmcgui_mod=xbmcgui,
        xbmcvfs_mod=xbmcvfs,
        store=None,
        oauth=None,
        client=None,
        home_win=None,
        sync_workers=False,
    ):
        self.addon = addon or xbmcaddon.Addon()
        self.xbmc = xbmc_mod
        self.xbmcgui = xbmcgui_mod
        self.xbmcvfs = xbmcvfs_mod
        self.addon_path = self.addon.getAddonInfo('path')
        self.profile_dir = self.xbmcvfs.translatePath(self.addon.getAddonInfo('profile'))
        self.home = home_win if home_win is not None else self.xbmcgui.Window(10000)
        self._sync_workers = bool(sync_workers)

        self.store = store or store_mod.Store(self.profile_dir)
        self.oauth = oauth or oauth_mod.OAuthManager(
            self.store,
            client_id=self._setting('oauth_client_id', ''),
            client_secret='',
            allow_builtin=True,
        )
        self.client = client or innertube.YTMClient(
            language=self._setting('language', 'en'),
            region=self._setting('region', 'US'),
            oauth=self.oauth,
            log=self._log,
        )
        self.js_solver = js_solver.YouTubeJsSolver(
            addon_path=self.addon_path,
            profile_dir=self.profile_dir,
            store=self.store,
            log=self._log,
        )
        self.ctrl = ctrl_mod.YTMController(
            store=self.store,
            oauth=self.oauth,
            client=self.client,
            xbmc_mod=self.xbmc,
            xbmcgui_mod=self.xbmcgui,
            get_setting=self._setting,
            set_setting=self._set_setting,
            home_win=self.home,
            log=self._log,
        )
        self._migrate_gui_secret()
        self.manifests = dash.ManifestStore(dash.default_manifest_dir(self.profile_dir))
        self.proxy = None
        self.http_server = None
        self.peer_discovery = None
        self.lounge_receivers = {}
        self.ssdp_responder = None

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._restart_needed = threading.Event()
        self._net_snapshot = None
        self._audio_snap = None

        # Per-track runtime state and event-driven caches
        self._loaded_stream = ''
        self._skips = None
        self._skips_for_stream = ''
        self._prev_sample = None
        self._play_sample = None  # (video_id, position, duration, track) of the playing YTM4K track
        self._saved_sample = None
        self._last_prune_at = 0.0
        self._solver_checked_at = 0.0
        self._premium_probe_at = 0.0
        self._premium_probe_running = False
        self._last_sse_push = 0.0
        self._prebuffered_for = ''
        self._autoplayed_for = ''
        self._last_lounge_sig = None
        self._last_lounge_vol = None
        self._lounge_idle_ticks = 0

        self._vol_cache = None  # (volume, muted) updated by Application.OnVolumeChanged
        self._playlist_rev = 0
        # Monotonic generations: a notification bumps *_gen; a refresh records the generation read before the refresh in *_seen.
        self._snap_gen = 1
        self._snap_seen = 0
        self._item_gen = 1
        self._item_seen = 0
        self._last_playing_file = ''
        self._last_pos = None
        self._cached_playerid = None
        self._cached_ptype = ''
        self._cached_paused = False
        self._cached_q_idx = 0
        self._cached_item_key = None
        self._cached_item = {}
        self._cached_next_key = None
        self._cached_next_item = None
        self._last_next_props = None
        self._status_snapshot = None

    def _migrate_gui_secret(self):
        self.ctrl.migrate_gui_credentials()
        self.ctrl.sync_auth_settings()

    def _log(self, msg, level=None):
        lvl = self.xbmc.LOGINFO if level is None else level
        self.xbmc.log('[%s] %s' % (ADDON_ID, msg), lvl)

    def _setting(self, key, default=''):
        val = self.addon.getSetting(key)
        return val if val not in (None, '') else default

    def _setting_bool(self, key, default=True):
        try:
            return self.addon.getSettingBool(key)
        except Exception:
            raw = str(self._setting(key, str(default))).lower()
            return raw in ('true', '1', 'yes')

    def _set_setting(self, key, value):
        self.addon.setSetting(key, str(value))

    def _network_snapshot(self):
        return (
            self._setting_bool('webcast_enabled', True),
            self._setting('webcast_port', '8765'),
            self._setting_bool('webcast_lan_access', True),
            self._setting_bool('lan_discovery', True),
            self._setting_bool('lounge_enabled', True),
            self._setting_bool('dial_enabled', True),
        )

    def _audio_snapshot(self):
        return (
            self._setting('audio_codec', 'opus'),
            self._setting('language', 'en'),
            self._setting('region', 'US'),
            bool(self.oauth.is_signed_in()),
            self._setting_bool('volume_normalization', True),
            self._setting('target_loudness', '-23'),
        )

    def _audio_gain_for(self, info):
        enabled = self._setting_bool('volume_normalization', True)
        target = self._setting('target_loudness', '-23')
        return audio_proxy.compute_gain_db(
            info.get('track_lufs') if isinstance(info, dict) else None,
            target_lufs=target,
            enabled=enabled,
        )

    def _sync_library_async(self, keys=None, force=False):
        if not keys and not self.oauth.is_signed_in():
            return

        def _worker():
            try:
                counts = self.ctrl.sync_library(force=force, keys=keys)
                if counts:
                    self._log('Synced cloud library: %s' % counts)
            except Exception as exc:
                self._log('Background library sync failed: %s' % exc, self.xbmc.LOGWARNING)

        self._spawn(_worker, 'ytm4k-lib-sync')

    def _sabr_eligible(self):
        """256 kbps SABR needs a signed-in account not known to lack Premium, and the QuickJS binary."""
        return bool(
            self.oauth.is_signed_in()
            and self.ctrl.cached_premium_status() != 'no'
            and self.js_solver.has_qjs_binary()
        )

    def _check_premium_async(self):
        """Probe Premium after a track came without 256 kbps formats, at most once per interval."""
        now = time.monotonic()
        with self._lock:
            if self._premium_probe_running or (self._premium_probe_at and now - self._premium_probe_at < PREMIUM_PROBE_INTERVAL):
                return
            self._premium_probe_running = True
            self._premium_probe_at = now

        def _worker():
            try:
                if self.ctrl.recheck_premium() == 'no':
                    self._log('Account has no 256 kbps Premium audio; standard audio until the next check')
            except Exception as exc:
                self._log('Premium check failed: %s' % exc, self.xbmc.LOGWARNING)
            finally:
                with self._lock:
                    self._premium_probe_running = False

        self._spawn(_worker, 'ytm4k-premium-check')

    def handle_settings_changed(self):
        """Apply Kodi settings updates without wiping proxy cache on display-only changes."""
        prev_signed_in = bool(self._audio_snap[3]) if self._audio_snap else False
        self._migrate_gui_secret()
        self.ctrl.invalidate_auth_summary()
        audio_snap = self._audio_snapshot()
        if self.proxy is not None and audio_snap != self._audio_snap:
            self.proxy.invalidate()
        self._audio_snap = audio_snap
        now_signed_in = bool(audio_snap[3])
        if self._sabr_eligible():
            self.js_solver.warm_async()
        if now_signed_in and not prev_signed_in:
            self._sync_library_async(force=True)
        room = self.ctrl.room_name()
        if self.http_server is not None:
            self.http_server.room_name = room
        if self.peer_discovery is not None:
            self.peer_discovery.room_name = room
        for recv in self.lounge_receivers.values():
            recv.screen_name = room
        if self._network_snapshot() != self._net_snapshot:
            self._restart_needed.set()

    def _resolve_audio(self, video_id):
        codec = self._setting('audio_codec', 'opus')
        if self.ctrl.cached_premium_status() == 'no' and self.ctrl.auth_verification_stale():
            # A "no" answer older than the verification TTL may be outdated (the user bought Premium).
            try:
                self.ctrl.verify_account()
            except Exception as exc:
                self._log('Premium re-verification failed: %s' % exc, self.xbmc.LOGWARNING)
        allow_sabr = self._sabr_eligible()
        try:
            info = self.client.resolve_audio_stream(
                video_id,
                preferred_codec=codec,
                js_solver=self.js_solver if allow_sabr else None,
                allow_sabr=allow_sabr,
            )
        except TypeError:
            return self.client.resolve_audio_stream(video_id, preferred_codec=codec)
        # The TV player answered without any 256 kbps format. Unless Premium is confirmed, check the account
        # once, so later tracks of a standard account skip the extra TV player request.
        if isinstance(info, dict) and info.pop('premium_absent', False) and self.ctrl.cached_premium_status() != 'yes':
            self._check_premium_async()
        return info

    def _resolve_standard_audio(self, video_id):
        codec = self._setting('audio_codec', 'opus')
        fn = getattr(self.client, 'resolve_standard_audio_stream', None)
        if callable(fn):
            return fn(video_id, preferred_codec=codec)
        return self.client.resolve_audio_stream(video_id, preferred_codec=codec)

    def _sb_settings(self):
        return {
            'sponsorblock': self._setting_bool('sponsorblock', True),
            'sponsorblock_music_offtopic': self._setting_bool('sponsorblock_music_offtopic', True),
            'sponsorblock_intro_outro': self._setting_bool('sponsorblock_intro_outro', True),
            'sponsorblock_sponsor': self._setting_bool('sponsorblock_sponsor', True),
        }

    def _spawn(self, target, name):
        if self._sync_workers:
            target()
            return
        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()

    def _get_volume_cached(self):
        with self._lock:
            vol = self._vol_cache
        if vol is not None:
            return vol
        vol = kodi_bridge.get_volume_state(self.xbmc)
        with self._lock:
            if self._vol_cache is None:
                self._vol_cache = vol
            return self._vol_cache

    def get_cached_brief_state(self):
        """Return (now_playing_title, playback_mode) from cached service state with zero JSON-RPC."""
        with self._lock:
            snap = dict(self._status_snapshot) if isinstance(self._status_snapshot, dict) else None
        if snap is None or not snap.get('playing'):
            return '', self.ctrl.playback_mode()
        title = snap.get('title') or ''
        artist = snap.get('artist') or ''
        if artist and title:
            title = '%s - %s' % (artist, title)
        return title, self.ctrl.playback_mode()

    def get_cached_status(self):
        """Return cached playback + auth status snapshot for SSE with minimal JSON-RPC."""
        with self._lock:
            snap = dict(self._status_snapshot) if isinstance(self._status_snapshot, dict) else None
        if snap is None:
            return self.ctrl.get_status()
        summary = self.ctrl.get_auth_summary()
        snap['room_name'] = self.ctrl.room_name()
        snap['playback_mode'] = self.ctrl.playback_mode()
        snap['signed_in'] = summary['signed_in']
        snap['oauth_configured'] = summary['oauth_configured']
        snap['account_name'] = summary['account_name']
        snap['account_handle'] = summary['account_handle']
        snap['auth_status'] = summary['status_label']
        snap['auth_validity'] = summary['validity']
        snap['auth_premium'] = summary['premium']
        return snap

    def handle_notification(self, sender, method, data):
        if sender == 'xbmc' and method == 'Application.OnVolumeChanged':
            try:
                payload = json.loads(data) if isinstance(data, str) and data else (data if isinstance(data, dict) else {})
            except (TypeError, ValueError):
                payload = {}
            if isinstance(payload, dict) and 'volume' in payload:
                vol = int(round(float(payload['volume'])))
                muted = bool(payload.get('muted'))
                with self._lock:
                    self._vol_cache = (vol, muted)
                    if isinstance(self._status_snapshot, dict):
                        self._status_snapshot['volume'] = vol
                        self._status_snapshot['muted'] = muted
                self._last_lounge_vol = (vol, muted)
                for recv in self.lounge_receivers.values():
                    if recv.has_senders:
                        recv.notify_local_volume(vol, muted)
            if self.http_server:
                self.http_server.notify_status_change()
            return
        if sender == 'xbmc' and method in (
            'Playlist.OnAdd', 'Playlist.OnRemove', 'Playlist.OnClear', 'Player.OnPropertyChanged',
        ):
            with self._lock:
                self._playlist_rev += 1
                # A removal before the current item, or a shuffle or repeat change, shifts the queue index and next track.
                self._snap_gen += 1
            if self.http_server:
                self.http_server.notify_status_change()
            return
        if sender == 'xbmc' and method in (
            'Player.OnPlay', 'Player.OnAVStart', 'Player.OnAVChange',
            'Player.OnPause', 'Player.OnResume', 'Player.OnSeek', 'Player.OnSpeedChanged',
        ):
            with self._lock:
                self._snap_gen += 1
                if method in ('Player.OnPlay', 'Player.OnAVStart', 'Player.OnAVChange'):
                    self._item_gen += 1
                    self._playlist_rev += 1
                elif method == 'Player.OnSeek':
                    # The snapshot still holds the old position: the next tick (within 1 s) pushes the new one.
                    self._last_sse_push = 0.0
                elif method == 'Player.OnPause':
                    self._cached_paused = True
                    if isinstance(self._status_snapshot, dict):
                        self._status_snapshot['paused'] = True
                elif method == 'Player.OnResume':
                    self._cached_paused = False
                    if isinstance(self._status_snapshot, dict):
                        self._status_snapshot['paused'] = False
            if method == 'Player.OnPause':
                self._save_play_position()
            # During YTM4K playback the next tick pushes the seek with the new position.
            if self.http_server and not (method == 'Player.OnSeek' and self._loaded_stream):
                self.http_server.notify_status_change()
            if self._loaded_stream or method in ('Player.OnPlay', 'Player.OnAVStart'):
                self._push_lounge_state_async()
            return
        if sender == 'xbmc' and method == 'Player.OnStop':
            self._save_play_position()
            with self._lock:
                self._snap_gen += 1
                self._item_gen += 1
                self._playlist_rev += 1
                self._cached_playerid = None
                self._cached_paused = False
                # No pinned idle snapshot: get_cached_status() reads the live status until YTM4K plays again.
                self._status_snapshot = None
            if self.http_server:
                self.http_server.notify_status_change()
            return
        if sender != ADDON_ID:
            return
        name = str(method or '').split('.')[-1]
        if name == 'ToggleLike':
            try:
                self.ctrl.toggle_like({})
                if self.http_server:
                    self.http_server.notify_status_change()
            except Exception as exc:
                self._log('ToggleLike failed: %s' % exc, self.xbmc.LOGWARNING)
        elif name == 'ToggleMode':
            try:
                self.ctrl.toggle_playback_mode(reopen=True)
                with self._lock:
                    self._playlist_rev += 1
                    self._snap_gen += 1
                if self.http_server:
                    self.http_server.notify_status_change()
            except Exception as exc:
                self._log('ToggleMode failed: %s' % exc, self.xbmc.LOGWARNING)
        elif name == 'SyncLibrary':
            try:
                payload = json.loads(data) if isinstance(data, str) and data else (data if isinstance(data, dict) else {})
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            raw_keys = payload.get('keys')
            keys = [str(k) for k in raw_keys if k] if isinstance(raw_keys, list) and raw_keys else None
            if 'force' in payload:
                force = bool(payload['force'])
            else:
                # Legacy empty payload {} forces a full refresh; targeted keys default to force=False.
                force = (keys is None)
            self._sync_library_async(keys=keys, force=force)
        elif name == 'FillQueue':
            try:
                payload = json.loads(data) if isinstance(data, str) and data else data
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, dict):
                self._spawn(lambda: self._fill_queue(payload), 'ytm4k-queue-fill')

    def _fill_queue(self, payload):
        """Append the rest of a list that a plugin invocation started, in list order."""
        key = str(payload.get('key') or '')
        gen = str(payload.get('gen') or '')
        pl_id = payload.get('playlist')
        if not gen or key != kodi_bridge.QUEUE_FILL_KEY_PREFIX + gen or pl_id not in (
                kodi_bridge.PLAYLIST_MUSIC, kodi_bridge.PLAYLIST_VIDEO):
            return
        tracks, _fresh = self.store.cache_get_stale(key)
        self.store.cache_delete(prefix=key)
        if isinstance(tracks, list):
            kodi_bridge.fill_playlist(
                self.xbmc, self.xbmcgui, self.home, tracks, gen, pl_id,
                mode_override=str(payload.get('mode_override') or ''), want_video=bool(payload.get('video')),
            )

    def start_subsystems(self):
        now = time.time()
        self.store.cache_prune(now=now)
        self.manifests.prune()
        self._last_prune_at = now
        self.ctrl.sync_auth_settings()
        if self.ctrl.auth_verification_stale():
            def _verify_worker():
                try:
                    self.ctrl.verify_account()
                except Exception as exc:
                    self._log('Background account verification failed: %s' % exc, self.xbmc.LOGWARNING)
            self._spawn(_verify_worker, 'ytm4k-auth-verify')
        self._net_snapshot = self._network_snapshot()
        self._audio_snap = self._audio_snapshot()

        if self._sabr_eligible():
            self.js_solver.warm_async()
        if self.oauth.is_signed_in():
            self._sync_library_async(force=False)

        if self.proxy is None:
            self.proxy = audio_proxy.AudioProxyManager(
                resolver=self._resolve_audio,
                fallback_resolver=self._resolve_standard_audio,
                on_stream_resolved=self.ctrl.record_resolved_stream,
                gain_calculator=self._audio_gain_for,
                prebuffer_bytes=512 * 1024,
                max_cache_tracks=3,
                url_ttl=1800,
            )

        device_uuid = self.store.get_or_create_device_uuid()
        room_name = self.ctrl.room_name()
        lan_requested = self._setting_bool('webcast_lan_access', True) and self._setting_bool('webcast_enabled', True)
        bind_addr = '0.0.0.0' if lan_requested else '127.0.0.1'
        raw_port = self._setting('webcast_port', '8765')
        port = int(raw_port) if str(raw_port).isdigit() else 8765

        if self._setting_bool('lounge_enabled', True):
            # One screen per client theme: YouTube ('cl') and YouTube Music ('m').
            self.lounge_receivers = {
                theme: lounge.LoungeReceiver(
                    self.store,
                    theme=theme,
                    screen_name=room_name,
                    on_command=self.ctrl.handle_lounge_command,
                    get_state=self._lounge_state,
                    get_volume=self._get_volume_cached,
                    log=self._log,
                )
                for theme in lounge.THEMES
            }

        web_dir = os.path.join(self.addon_path, 'resources', 'web')
        lan_active = lan_requested
        try:
            self.http_server = webcast.WebCastServer(
                controller=self.ctrl,
                web_dir=web_dir,
                manifest_store=self.manifests,
                audio_proxy=self.proxy,
                lounges=self.lounge_receivers,
                discovery=None,
                qr_module=qr,
                bind_address=bind_addr,
                port=port,
                device_uuid=device_uuid,
                room_name=room_name,
                log=self._log,
                get_status=self.get_cached_status,
            )
            self.home.setProperty('YTM4K.HttpPort', str(self.http_server.port))
            self._log('HTTP server listening on %s:%d' % (bind_addr, self.http_server.port))
        except OSError as exc:
            # Fallback to ephemeral loopback port so DASH + AudioProxy still work.
            # Do NOT advertise LAN discovery or DIAL when bound to loopback only.
            lan_active = False
            self._log('Port %d unavailable (%s); falling back to ephemeral loopback' % (port, exc), self.xbmc.LOGWARNING)
            self.http_server = webcast.WebCastServer(
                controller=self.ctrl,
                web_dir=web_dir,
                manifest_store=self.manifests,
                audio_proxy=self.proxy,
                lounges=self.lounge_receivers,
                discovery=None,
                qr_module=qr,
                bind_address='127.0.0.1',
                port=0,
                device_uuid=device_uuid,
                room_name=room_name,
                log=self._log,
                get_status=self.get_cached_status,
            )
            self.home.setProperty('YTM4K.HttpPort', str(self.http_server.port))

        if lan_active and self._setting_bool('lan_discovery', True):
            self.peer_discovery = discovery.PeerDiscovery(
                device_uuid=device_uuid,
                room_name=room_name,
                http_port=self.http_server.port,
                get_brief=self.get_cached_brief_state,
                log=self._log,
            )
            self.http_server.discovery = self.peer_discovery
            try:
                self.peer_discovery.start()
            except OSError as exc:
                self._log('LAN peer discovery disabled: %s' % exc, self.xbmc.LOGWARNING)

        for recv in self.lounge_receivers.values():
            recv.start()

        if lan_active and self._setting_bool('dial_enabled', True):
            loc_url = 'http://%s:%d/dial/dd.xml' % (discovery.get_local_ip(), self.http_server.port)
            self.ssdp_responder = dial.SSDPResponder(loc_url, device_uuid, log=self._log)
            try:
                self.ssdp_responder.start()
            except OSError as exc:
                self._log('DIAL SSDP responder disabled: %s' % exc, self.xbmc.LOGWARNING)

    def _end_video_playback(self, player):
        pos = self.xbmc.getInfoLabel('VideoPlayer.PlaylistPosition')
        length = self.xbmc.getInfoLabel('VideoPlayer.PlaylistLength')
        if str(pos).isdigit() and str(length).isdigit() and int(pos) < int(length):
            player.playnext()
        else:
            player.stop()

    def _load_sponsorblock_async(self, stream_url, video_id, categories):
        def worker():
            try:
                segs = sponsorblock.fetch_segments(video_id, categories=categories)
            except Exception as exc:
                self._log('SponsorBlock lookup failed: %s' % exc, self.xbmc.LOGWARNING)
                return
            with self._lock:
                if self._loaded_stream == stream_url and not self._stop_event.is_set():
                    self._skips = sponsorblock.SegmentSkips(segs)
                    self._skips_for_stream = stream_url
        self._spawn(worker, 'ytm4k-sb')

    def _append_autoplay_async(self, current_id, mode):
        def worker():
            try:
                queue = kodi_bridge.get_queue_items(self.xbmc, playback_mode=mode, start=0, limit=200)
                existing_ids = set(item.get('video_id') for item in queue if item.get('video_id'))
                existing_ids.add(current_id)
                radio = [t for t in self.client.get_radio(current_id, limit=15) if t.get('video_id') not in existing_ids]
                if radio and not self._stop_event.is_set():
                    kodi_bridge.queue_tracks(
                        self.xbmc, self.xbmcgui, radio[:10], play_next=False, playback_mode=mode
                    )
                    with self._lock:
                        self._playlist_rev += 1
            except Exception as exc:
                self._log('Autoplay radio failed: %s' % exc, self.xbmc.LOGWARNING)
        self._spawn(worker, 'ytm4k-autoplay')

    def _lounge_state(self):
        """Playback state for Lounge remotes: Kodi's state only while a YTM4K stream plays.

        Reports read the snapshot and next track that the 1-second tick keeps current. Only a player or
        queue event that arrived after the last tick makes a report read Kodi directly.
        """
        mode = self.ctrl.playback_mode()
        with self._lock:
            snap = dict(self._status_snapshot) if isinstance(self._status_snapshot, dict) else None
            current = self._snap_gen == self._snap_seen and self._item_gen == self._item_seen
            if snap is not None:
                current = current and self._cached_next_key == (snap.get('queue_index', 0), mode, self._playlist_rev)
            next_item = self._cached_next_item
        if current:
            state = snap if snap is not None else {'playing': False}
            vol, muted = self._get_volume_cached()
            state.setdefault('volume', vol)
            state.setdefault('muted', muted)
        else:
            try:
                player = self.xbmc.Player()
                playing_file = player.getPlayingFile() if player.isPlaying() else ''
            except RuntimeError:
                playing_file = ''
            vol = self._get_volume_cached()
            state = kodi_bridge.get_playback_state(self.xbmc, self.home, playing_file=playing_file, volume_state=vol)
        if not state.get('playing') or not state.get('is_ytm'):
            return {'playing': False, 'volume': state['volume'], 'muted': state['muted']}
        index = int(state.get('queue_index') or 0)
        state['has_previous'] = index > 0
        # Autoplay radio appends a next track when the queue runs out.
        if self._setting_bool('autoplay_radio', True):
            state['has_next'] = True
        elif current:
            state['has_next'] = bool(next_item)
        else:
            state['has_next'] = bool(kodi_bridge.get_next_queue_item(self.xbmc, index, playback_mode=mode))
        return state

    def _sync_active_track_properties(self, current_id, state, playing_file, ts):
        """Promote staged resolve metadata or sync Home properties to the actually playing track."""
        if not valid_video_id(current_id):
            return
        pending = kodi_bridge.consume_pending_resolve(self.home, current_id)
        if pending is not None:
            track = pending.get('track') or {'video_id': current_id, 'title': current_id}
            liked = self.store.is_favorite(current_id)
            kodi_bridge.publish_now_playing_properties(
                self.home,
                track,
                pending.get('mode') or self.ctrl.playback_mode(),
                liked=liked,
                stream_url=pending.get('stream_url') or playing_file,
                is_video=bool(pending.get('is_video')),
            )
            self._last_next_props = None
            self.store.record_play(
                track,
                position=0.0,
                duration=float(track.get('duration') or state.get('duration') or 0.0),
                increment=True,
                now=ts,
            )
            return
        if current_id != (self.home.getProperty('YTM4K.CurrentTrackId') or ''):
            track = {
                'video_id': current_id,
                'title': state.get('title') or current_id,
                'artist': state.get('artist') or '',
                'album': state.get('album') or '',
                'thumbnail': state.get('thumbnail') or '',
                'duration': int(state.get('duration') or 0),
            }
            liked = self.store.is_favorite(current_id)
            kodi_bridge.publish_now_playing_properties(
                self.home,
                track,
                self.ctrl.playback_mode(),
                liked=liked,
                stream_url=playing_file,
                is_video=(state.get('player_type') == 'video'),
            )
            self._last_next_props = None

    def _save_play_position(self, now=None):
        """Write the last sampled position of the playing track to the listen history if the position changed.

        Runs on pause, stop, track change, and service shutdown instead of every 30 seconds. A power loss
        loses only the progress since the last of those events.
        """
        sample = self._play_sample
        if sample is None or sample[:3] == self._saved_sample:
            return
        self._saved_sample = sample[:3]
        vid, pos, total, state = sample
        same = state.get('video_id') == vid
        self.store.record_play(
            {
                'video_id': vid,
                'title': (state.get('title') if same else '') or vid,
                'artist': (state.get('artist') if same else '') or '',
                'album': (state.get('album') if same else '') or '',
                'thumbnail': (state.get('thumbnail') if same else '') or '',
                'duration': int(total or 0),
            },
            position=pos,
            duration=total,
            increment=False,
            now=now,
        )

    def _push_lounge_state_async(self):
        for recv in self.lounge_receivers.values():
            if recv.has_senders:
                if self._sync_workers:
                    recv.report_now_playing()
                else:
                    recv.request_report()

    def _build_tick_state(self, playing_file, pos, total):
        """Build playback state using cached player/item/volume metadata; query JSON-RPC only on changes."""
        vol, muted = self._get_volume_cached()
        with self._lock:
            snap_gen = self._snap_gen
            snap_dirty = snap_gen != self._snap_seen
            item_gen = self._item_gen
            item_dirty = item_gen != self._item_seen
            last_file = self._last_playing_file
            last_pos = self._last_pos
            playerid = self._cached_playerid
            ptype = self._cached_ptype
            paused = self._cached_paused
            q_idx = self._cached_q_idx

        file_changed = (playing_file != last_file)
        pos_stalled = (last_pos is not None and pos == last_pos and not paused)
        resumed = (last_pos is not None and pos != last_pos and paused)

        if file_changed or snap_dirty or playerid is None or pos_stalled or resumed:
            if file_changed or snap_dirty or playerid is None:
                playerid, ptype = kodi_bridge.get_active_player(self.xbmc)
            if playerid is not None:
                props = kodi_bridge.jsonrpc(
                    self.xbmc,
                    'Player.GetProperties',
                    {'playerid': playerid, 'properties': ['speed', 'position']},
                ) or {}
                if isinstance(props, dict):
                    paused = (props.get('speed', 1) == 0)
                    q_idx = int(props.get('position') or 0)
            with self._lock:
                self._cached_playerid = playerid
                self._cached_ptype = ptype
                self._cached_paused = paused
                self._cached_q_idx = q_idx
                self._snap_seen = snap_gen

        item_key = (playing_file, q_idx, playerid)
        if file_changed or item_dirty or item_key != self._cached_item_key:
            item = {}
            if playerid is not None:
                item_resp = kodi_bridge.jsonrpc(
                    self.xbmc,
                    'Player.GetItem',
                    {'playerid': playerid, 'properties': ['title', 'artist', 'album', 'thumbnail', 'duration', 'file']},
                ) or {}
                raw_item = item_resp.get('item') if isinstance(item_resp, dict) else {}
                if isinstance(raw_item, dict):
                    item = raw_item
            with self._lock:
                self._cached_item = item
                self._cached_item_key = item_key
                self._item_seen = item_gen
        else:
            item = self._cached_item

        self._last_playing_file = playing_file
        self._last_pos = pos
        return kodi_bridge.build_playback_state(
            self.home,
            playing_file=playing_file,
            playerid=playerid,
            ptype=ptype,
            playing=True,
            paused=paused,
            position=pos,
            duration=total,
            queue_index=q_idx,
            volume=vol,
            muted=muted,
            item=item,
        )

    def _update_next_track_properties(self, next_item):
        if next_item:
            thumb = str(next_item.get('thumbnail') or '')
            sig = (
                True,
                str(next_item.get('title') or ''),
                str(next_item.get('artist') or ''),
                str(next_item.get('album') or ''),
                thumb,
            )
            if sig == self._last_next_props:
                return
            self._last_next_props = sig
            self.home.setProperty('YTM4K.NextTrackAvailable', 'true')
            self.home.setProperty('YTM4K.NextTrackTitle', sig[1])
            self.home.setProperty('YTM4K.NextTrackArtist', sig[2])
            self.home.setProperty('YTM4K.NextTrackAlbum', sig[3])
            self.home.setProperty('YTM4K.NextTrackThumb', sig[4])
            self.home.setProperty('YTM4K.NextTrackFanart', sig[4])
        else:
            sig = (False, '', '', '', '')
            if sig == self._last_next_props:
                return
            self._last_next_props = sig
            self.home.clearProperty('YTM4K.NextTrackAvailable')

    def tick(self, player, now=None):
        """One 1-second service iteration (non-blocking)."""
        ts = time.time() if now is None else now

        if self._restart_needed.is_set():
            self._restart_needed.clear()
            self.stop_subsystems()
            self.start_subsystems()

        if self._last_prune_at > 0.0 and (ts - self._last_prune_at) >= PRUNE_INTERVAL:
            self._last_prune_at = ts
            self.store.cache_prune(now=ts)
            self.manifests.prune()

        try:
            playing_file = player.getPlayingFile() if player.isPlaying() else ''
        except RuntimeError:
            playing_file = ''

        is_ytm = bool(playing_file and kodi_bridge.is_ytm_stream(playing_file, self.home))

        if not is_ytm:
            if self._loaded_stream:
                self._save_play_position(now=ts)
                self._play_sample = None
                with self._lock:
                    self._loaded_stream = ''
                    self._skips = None
                    self._skips_for_stream = ''
                    self._cached_item_key = None
                    self._cached_next_key = None
                    self._last_playing_file = ''
                    self._last_pos = None
                    # Kodi plays other media or nothing: get_cached_status() falls back to the live status.
                    self._status_snapshot = None
                self._prev_sample = None
                self._prebuffered_for = ''
                self._autoplayed_for = ''
                if self.http_server:
                    self.http_server.notify_status_change()
            self._lounge_idle_ticks += 1
            if self._last_lounge_sig is not None and self._lounge_idle_ticks >= LOUNGE_IDLE_TICKS:
                # YTM4K playback ended or Kodi plays other content: tell connected remotes once.
                self._last_lounge_sig = None
                self._push_lounge_state_async()
            if (ts - self._solver_checked_at) >= SOLVER_IDLE_CHECK_INTERVAL:
                # Refresh expired player metadata while idle, so the next track start finds fresh metadata.
                self._solver_checked_at = ts
                if self._sabr_eligible():
                    self.js_solver.refresh_if_stale()
            return
        self._lounge_idle_ticks = 0

        try:
            pos = float(player.getTime())
            total = float(player.getTotalTime())
        except RuntimeError:
            return

        mode = self.ctrl.playback_mode()
        state = self._build_tick_state(playing_file, pos, total)
        url_track = kodi_bridge.ytm_track_from_url(playing_file)
        current_id = (
            (state.get('video_id') if state.get('is_ytm') else '')
            or (url_track['video_id'] if url_track else '')
            or kodi_bridge.ytm_stream_video_id(playing_file, self.home)
            or (self.home.getProperty('YTM4K.CurrentTrackId') or '')
        )
        self._sync_active_track_properties(current_id, state, playing_file, ts)
        with self._lock:
            self._status_snapshot = dict(state)
            playlist_rev = self._playlist_rev

        stream_key = '%s|%s' % (current_id, playing_file)
        if stream_key != self._loaded_stream:
            # The previous track keeps the last position that the track played to.
            self._save_play_position(now=ts)
            with self._lock:
                self._loaded_stream = stream_key
                self._skips = None
                self._skips_for_stream = ''
            self._prev_sample = None
            self._prebuffered_for = ''
            self._autoplayed_for = ''
            is_video = self.home.getProperty('YTM4K.IsVideo') == 'true'
            vid = self.home.getProperty('YTM4K.VideoId') or ''
            if is_video and valid_video_id(vid):
                cats = sponsorblock.categories_for(self._sb_settings())
                if cats:
                    self._load_sponsorblock_async(stream_key, vid, cats)
            if self.http_server:
                self._last_sse_push = ts
                self.http_server.notify_status_change()

        self._play_sample = (current_id, pos, total, state) if valid_video_id(current_id) else None

        q_idx = state.get('queue_index', 0)
        next_key = (q_idx, mode, playlist_rev)
        if next_key != self._cached_next_key:
            self._cached_next_item = kodi_bridge.get_next_queue_item(self.xbmc, q_idx, playback_mode=mode)
            self._cached_next_key = next_key
        next_item = self._cached_next_item
        self._update_next_track_properties(next_item)

        remaining = (total - pos) if total > 0 else 999.0
        if (
            next_item
            and self.proxy is not None
            and valid_video_id(next_item.get('video_id') or '')
            and remaining <= PREBUFFER_LEAD_SEC
            and self._setting_bool('prebuffer_next', True)
            and self._prebuffered_for != next_item['video_id']
        ):
            self._prebuffered_for = next_item['video_id']
            self.proxy.prebuffer(next_item['video_id'])

        if (
            not next_item
            and valid_video_id(current_id)
            and remaining <= AUTOPLAY_LEAD_SEC
            and self._setting_bool('autoplay_radio', True)
            and self._autoplayed_for != current_id
        ):
            self._autoplayed_for = current_id
            self._append_autoplay_async(current_id, mode)

        sig = (current_id, state.get('paused'), q_idx, int(pos // 5))
        if sig != self._last_lounge_sig:
            self._last_lounge_sig = sig
            self._push_lounge_state_async()
        vol_sig = (state.get('volume'), state.get('muted'))
        if vol_sig != self._last_lounge_vol:
            self._last_lounge_vol = vol_sig
            for recv in self.lounge_receivers.values():
                if recv.has_senders:
                    recv.notify_local_volume(vol_sig[0], vol_sig[1])

        if (
            self.http_server is not None
            and self.http_server.has_sse_clients()
            and (ts - self._last_sse_push) >= SSE_PLAYING_PUSH_INTERVAL
        ):
            self._last_sse_push = ts
            self.http_server.notify_status_change()

        # Gate SponsorBlock skipping and resume-position saves on steady forward progress.
        prev, self._prev_sample = self._prev_sample, pos
        if not sponsorblock.steady(prev, pos):
            return

        with self._lock:
            skips = self._skips if self._skips_for_stream == stream_key else None
        if skips is not None:
            seg = skips.check(pos)
            if seg is not None:
                if sponsorblock.ends_video(seg, total):
                    self._end_video_playback(player)
                else:
                    player.seekTime(seg['end'])
                if self._setting_bool('sponsorblock_notify', True):
                    self.xbmcgui.Dialog().notification(
                        self.addon.getAddonInfo('name'),
                        self.addon.getLocalizedString(32130) or 'Skipped non-music section',
                        self.addon.getAddonInfo('icon'),
                        2500,
                    )

    def stop_subsystems(self):
        self.home.clearProperty('YTM4K.HttpPort')
        if self.ssdp_responder is not None:
            self.ssdp_responder.stop()
            self.ssdp_responder = None
        for recv in self.lounge_receivers.values():
            recv.stop()
        self.lounge_receivers = {}
        if self.peer_discovery is not None:
            self.peer_discovery.stop()
            self.peer_discovery = None
        if self.http_server is not None:
            self.http_server.close()
            self.http_server = None
        if self.proxy is not None:
            self.proxy.close()
            self.proxy = None

    def run(self):
        service_self = self

        class Monitor(self.xbmc.Monitor):
            def onNotification(self, sender, method, data):
                service_self.handle_notification(sender, method, data)

            def onSettingsChanged(self):
                service_self.handle_settings_changed()

        monitor = Monitor()
        player = self.xbmc.Player()
        try:
            self.start_subsystems()
            self._log('YTM4K background service started')
            while not monitor.abortRequested():
                self.tick(player)
                if monitor.waitForAbort(1):
                    break
        finally:
            self._stop_event.set()
            self._save_play_position()
            self.stop_subsystems()
            # A subsystem restart (network settings) keeps the solver; only service shutdown closes the solver.
            self.js_solver.close()
            self.store.close()
            http_pool.close_all()
            self._log('YTM4K background service stopped')


def main():
    YTMService().run()


if __name__ == '__main__':
    main()
