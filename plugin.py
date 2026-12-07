# -*- coding: utf-8 -*-
"""
    YTM4K (YouTube Music for Kodi) - Plugin entry point.

    Supports signed-out catalog browsing, Google TV OAuth library access,
    local history/favorites/playlists, dynamic Home (Quick Picks & Listen Again),
    Audio-only (PAPlayer) and Music Video (DASH + inputstream.adaptive) playback,
    synced lyrics, and native on-TV QR code dialogs for Setup, Web-Cast, and
    YouTube Lounge TV-code pairing.

    SPDX-License-Identifier: GPL-2.0-only
"""

import hashlib
import json
import os
import struct
import sys
import threading
import time
from urllib.parse import quote, urlencode
import zlib

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

_ADDON_PATH = xbmcaddon.Addon().getAddonInfo('path')
_LIB_DIR = os.path.join(_ADDON_PATH, 'resources', 'lib')
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import controller as ctrl_mod  # noqa: E402
import innertube  # noqa: E402
import kodi_bridge  # noqa: E402
from models import normalize_playback_mode, normalize_track, valid_video_id  # noqa: E402
import oauth as oauth_mod  # noqa: E402
import routes  # noqa: E402
import store as store_mod  # noqa: E402


ADDON_ID = 'plugin.audio.ytm4k'
LIST_SNAPSHOT_TTL = 1800
# The service reads a handed-off queue fill within seconds; the entry expires if the service never does.
QUEUE_FILL_TTL = 600


def _kodi_major(xbmc_mod):
    raw = str(xbmc_mod.getInfoLabel('System.BuildVersion') or '')
    token = raw.split('.', 1)[0].strip()
    return int(token) if token.isdigit() else 21


def _hdr_enabled(addon, xbmc_mod):
    mode = (addon.getSetting('hdr') or 'auto').lower()
    if mode == 'off':
        return False
    if mode == 'on':
        return True
    return _kodi_major(xbmc_mod) >= 22 and bool(xbmc_mod.getInfoLabel('System.SupportedHDRTypes'))


def _ensure_solid_png(path, rgba):
    """Write a 1x1 solid RGBA PNG once for opaque Kodi dialog backdrops."""
    if os.path.exists(path):
        return path

    def _chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0)
    raw_scanline = b'\x00' + bytes(rgba)
    png = b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', ihdr) + _chunk(b'IDAT', zlib.compress(raw_scanline)) + _chunk(b'IEND', b'')
    try:
        with open(path, 'wb') as fh:
            fh.write(png)
        return path
    except OSError:
        return ''


def _show_qr_dialog(
    xbmcgui_mod,
    profile_dir,
    title,
    subtitle,
    url_text,
    code_text='',
    display_url='',
    status_text='',
    button_label='Close',
    poll_fn=None,
    poll_interval=2.0,
    poll_step=0.25,
    timeout_sec=300.0,
):
    """Display a native Kodi QR dialog with optional live background polling and auto-close."""
    import qr

    digest = hashlib.sha1(url_text.encode('utf-8')).hexdigest()[:10]
    qr_path = os.path.join(profile_dir, 'qr_%s.png' % digest)
    try:
        for fname in os.listdir(profile_dir):
            if fname.startswith('qr_') and fname.endswith('.png') and fname != ('qr_%s.png' % digest):
                try:
                    os.unlink(os.path.join(profile_dir, fname))
                except OSError:
                    pass
        qr.write_png(url_text, qr_path, scale=8, border=4)
    except Exception:
        qr_path = ''

    dim_path = _ensure_solid_png(os.path.join(profile_dir, 'ui_dim.png'), (0, 0, 0, 190))
    card_path = _ensure_solid_png(os.path.join(profile_dir, 'ui_card.png'), (20, 22, 30, 245))
    shown_url = display_url or url_text
    outcome = {'status': 'closed', 'error': ''}
    stop_event = threading.Event()
    close_lock = threading.Lock()

    class QRDialog(xbmcgui_mod.WindowDialog):
        def __init__(self):
            super(QRDialog, self).__init__()
            # Full-screen dim overlay and centered opaque card (1280x720 virtual coordinates)
            if dim_path:
                self.addControl(xbmcgui_mod.ControlImage(0, 0, 1280, 720, dim_path))
            if card_path:
                self.addControl(xbmcgui_mod.ControlImage(190, 45, 900, 630, card_path))
            self.addControl(xbmcgui_mod.ControlLabel(220, 65, 840, 42, '[B]%s[/B]' % title, alignment=2))
            self.addControl(xbmcgui_mod.ControlLabel(210, 110, 860, 40, subtitle, alignment=2))
            if qr_path and os.path.exists(qr_path):
                self.addControl(xbmcgui_mod.ControlImage(490, 160, 300, 300, qr_path))
            if code_text:
                self.addControl(xbmcgui_mod.ControlLabel(220, 472, 840, 42, '[B]%s[/B]' % code_text, alignment=2))
            self.addControl(xbmcgui_mod.ControlLabel(210, 518, 860, 34, shown_url, alignment=2))
            self.status_ctrl = None
            if status_text or poll_fn is not None:
                self.status_ctrl = xbmcgui_mod.ControlLabel(210, 554, 860, 34, status_text or '', alignment=2)
                self.addControl(self.status_ctrl)
            btn = xbmcgui_mod.ControlButton(540, 602, 200, 46, button_label)
            self.addControl(btn)
            self.setFocus(btn)

        def onControl(self, control):
            with close_lock:
                stop_event.set()
            self.close()

        def onAction(self, action):
            # Back / Escape / PreviousMenu
            if action.getId() in (9, 10, 92, 110):
                with close_lock:
                    stop_event.set()
                self.close()

    try:
        dlg = QRDialog()
    except Exception:
        lines = [subtitle, shown_url]
        if code_text:
            lines.insert(1, code_text)
        xbmcgui_mod.Dialog().ok(title, '\n'.join(lines))
        return outcome

    def _safe_close():
        with close_lock:
            if stop_event.is_set():
                return
            stop_event.set()
            dlg.close()

    worker = None
    if poll_fn is not None:
        def _poller():
            interval = max(0.01, float(poll_interval))
            step = max(0.005, min(float(poll_step), interval))
            deadline = time.time() + float(timeout_sec)
            while not stop_event.is_set() and time.time() < deadline:
                waited = 0.0
                while waited < interval and not stop_event.is_set():
                    chunk = min(step, interval - waited)
                    stop_event.wait(chunk)
                    waited += chunk
                if stop_event.is_set():
                    break
                try:
                    state, detail = poll_fn()
                except Exception as exc:
                    outcome['status'] = 'error'
                    outcome['error'] = str(exc)
                    _safe_close()
                    return
                if stop_event.is_set():
                    return
                if state == 'done':
                    outcome['status'] = 'done'
                    _safe_close()
                    return
                if state == 'error':
                    outcome['status'] = 'error'
                    outcome['error'] = str(detail or '')
                    _safe_close()
                    return
                if state == 'slow_down':
                    interval += float(detail or 5)
                elif state == 'status' and dlg.status_ctrl is not None and detail:
                    try:
                        dlg.status_ctrl.setLabel(str(detail))
                    except Exception:
                        pass
            if not stop_event.is_set():
                outcome['status'] = 'timeout'
                _safe_close()

        worker = threading.Thread(target=_poller, name='ytm4k-auth-poll', daemon=True)
        worker.start()

    try:
        dlg.doModal()
    finally:
        with close_lock:
            stop_event.set()
        if worker is not None and worker.is_alive():
            worker.join(timeout=5.0)
        del dlg
    return outcome


def _track_from_params(params, json_key=''):
    """Reconstruct a track dict from compact query params or legacy JSON param."""
    if json_key and params.get(json_key):
        try:
            parsed = json.loads(params[json_key])
            if isinstance(parsed, dict) and parsed.get('video_id'):
                return parsed
        except ValueError:
            pass
    vid = str(params.get('video_id') or params.get('id') or '').strip()
    if not vid:
        return {}
    return {
        'video_id': vid,
        'title': params.get('title') or vid,
        'artist': params.get('artist') or '',
        'album': params.get('album') or '',
        'duration': params.get('duration') or 0,
        'thumbnail': params.get('thumb') or '',
    }


class YTMPlugin(object):
    """Testable plugin dispatcher encapsulating Kodi add-on routes."""

    def __init__(
        self,
        addon=None,
        xbmc_mod=xbmc,
        xbmcgui_mod=xbmcgui,
        xbmcplugin_mod=xbmcplugin,
        xbmcvfs_mod=xbmcvfs,
        store=None,
        oauth=None,
        client=None,
        home_win=None,
    ):
        self.addon = addon or xbmcaddon.Addon()
        self.xbmc = xbmc_mod
        self.xbmcgui = xbmcgui_mod
        self.xbmcplugin = xbmcplugin_mod
        self.xbmcvfs = xbmcvfs_mod
        self.profile_dir = self.xbmcvfs.translatePath(self.addon.getAddonInfo('profile'))
        self.home = home_win if home_win is not None else self.xbmcgui.Window(10000)

        self.store = store or store_mod.Store(self.profile_dir)
        gui_cid = self.addon.getSetting('oauth_client_id') or ''
        self.oauth = oauth or oauth_mod.OAuthManager(
            self.store,
            client_id=gui_cid,
            client_secret='',
            allow_builtin=True,
        )
        self.client = client or innertube.YTMClient(
            language=self.addon.getSetting('language') or 'en',
            region=self.addon.getSetting('region') or 'US',
            oauth=self.oauth,
            log=self._log,
        )
        self.ctrl = ctrl_mod.YTMController(
            store=self.store,
            oauth=self.oauth,
            client=self.client,
            xbmc_mod=self.xbmc,
            xbmcgui_mod=self.xbmcgui,
            get_setting=self._get_setting,
            set_setting=self._set_setting,
            home_win=self.home,
            log=self._log,
        )
        self._manifests = None
        self._auth_poll_step = 0.25

    @property
    def manifests(self):
        if self._manifests is None:
            import dash
            self._manifests = dash.ManifestStore(dash.default_manifest_dir(self.profile_dir))
        return self._manifests

    def _log(self, msg, level=None):
        lvl = self.xbmc.LOGINFO if level is None else level
        self.xbmc.log('[%s] %s' % (ADDON_ID, msg), lvl)

    def _notify(self, msg, duration=3500):
        self.xbmcgui.Dialog().notification(
            self.addon.getAddonInfo('name'),
            str(msg),
            self.addon.getAddonInfo('icon'),
            duration,
        )

    def _loc(self, string_id):
        return self.addon.getLocalizedString(string_id) or str(string_id)

    def _get_setting(self, key, default=''):
        val = self.addon.getSetting(key)
        return val if val not in (None, '') else default

    def _set_setting(self, key, value):
        self.addon.setSetting(key, str(value))

    def _http_port(self):
        raw = self.home.getProperty('YTM4K.HttpPort') or self._get_setting('webcast_port', '8765')
        return int(raw) if str(raw).isdigit() else 8765

    def _build_dir_entry(self, label, path, is_folder=True, icon='', thumb='', subtitle='', **params):
        url = routes.build_url(routes.PLUGIN_BASE, path, **params)
        li = kodi_bridge.make_listitem(self.xbmcgui, label=label, label2=subtitle)
        art_img = thumb or icon
        if art_img:
            li.setArt({'icon': art_img, 'thumb': art_img, 'poster': art_img, 'fanart': art_img})
        if not is_folder:
            li.setProperty('IsPlayable', 'false')
        return (url, li, is_folder)

    def _add_batch(self, handle, batch):
        if not batch:
            return
        total = len(batch)
        add_batch = getattr(self.xbmcplugin, 'addDirectoryItems', None)
        if callable(add_batch):
            add_batch(handle, batch, totalItems=total)
        else:
            for item_url, item_li, is_dir in batch:
                self.xbmcplugin.addDirectoryItem(handle, item_url, item_li, isFolder=is_dir, totalItems=total)

    def _add_folder(self, handle, label, path, icon='', thumb='', subtitle='', **params):
        url, li, is_dir = self._build_dir_entry(
            label, path, is_folder=True, icon=icon, thumb=thumb, subtitle=subtitle, **params,
        )
        self.xbmcplugin.addDirectoryItem(handle, url, li, isFolder=is_dir)

    def _add_action(self, handle, label, path, icon='', thumb='', subtitle='', **params):
        """Add a non-folder, non-playable action row so Kodi expects no endOfDirectory."""
        url, li, is_dir = self._build_dir_entry(
            label, path, is_folder=False, icon=icon, thumb=thumb, subtitle=subtitle, **params,
        )
        self.xbmcplugin.addDirectoryItem(handle, url, li, isFolder=is_dir)

    def _trigger_library_sync(self, keys=None, force=False):
        payload = {'force': bool(force)}
        if keys:
            payload['keys'] = list(keys)
        # The NotifyAll builtin splits its arguments on the commas inside JSON data and drops the
        # announcement; JSON-RPC carries the data as one JSON object.
        kodi_bridge.jsonrpc(
            self.xbmc, 'JSONRPC.NotifyAll',
            {'sender': ADDON_ID, 'message': 'SyncLibrary', 'data': payload},
        )

    def _hand_off_queue_fill(self, spec, tracks):
        """Let the running service append the rest of a started list, so this invocation ends at once.

        Kodi waits for every thread of an invocation before the interpreter can serve the next one.
        """
        if not self.home.getProperty('YTM4K.HttpPort'):
            return False
        key = kodi_bridge.QUEUE_FILL_KEY_PREFIX + spec['gen']
        try:
            self.store.cache_set(key, tracks, ttl=QUEUE_FILL_TTL)
        except Exception as exc:
            self._log('Queue hand-off to the service failed: %s' % exc, self.xbmc.LOGWARNING)
            return False
        sent = kodi_bridge.jsonrpc(
            self.xbmc, 'JSONRPC.NotifyAll',
            {'sender': ADDON_ID, 'message': 'FillQueue', 'data': dict(spec, key=key)},
        )
        return sent == 'OK'

    def _end_dir(self, handle, succeeded=True, cache_to_disc=False):
        try:
            self.xbmcplugin.endOfDirectory(handle, succeeded=succeeded, cacheToDisc=cache_to_disc)
        except TypeError:
            self.xbmcplugin.endOfDirectory(handle, succeeded=succeeded)

    def _store_list_snapshot(self, list_context, norm_tracks):
        """Store the minimal playback fields of a listing under a content-addressed key; return the key."""
        snapshot = []
        for track in norm_tracks:
            item = {
                'type': 'track',
                'video_id': track['video_id'],
                'title': track.get('title') or '',
                'artist': track.get('artist') or '',
                'album': track.get('album') or '',
                'duration': track.get('duration') or 0,
                'thumbnail': track.get('thumbnail') or '',
                'is_video': bool(track.get('is_video')),
            }
            # Video modes play the music video counterpart, so the snapshot keeps that ID when known.
            if track.get('video_counterpart_id'):
                item['video_counterpart_id'] = track['video_counterpart_id']
            snapshot.append(item)
        digest = hashlib.sha1('\n'.join(t['video_id'] for t in snapshot).encode('utf-8')).hexdigest()[:16]
        ctx_key = 'listctx:%s:%s' % (list_context, digest)
        self.store.cache_set(ctx_key, snapshot, ttl=LIST_SNAPSHOT_TTL)
        return ctx_key

    def _add_tracks(self, handle, tracks, fav_ids=None, content='songs', list_context=None):
        self.xbmcplugin.setContent(handle, content)
        fav_ids = fav_ids if fav_ids is not None else self.store.favorite_ids()
        signed_in = self.oauth.is_signed_in()
        playback_mode = normalize_playback_mode(self._get_setting('playback_mode', 'audio_only'))
        norm_tracks = []
        for x in (tracks or []):
            if isinstance(x, dict) and x.get('type') == 'track' and x.get('video_id'):
                norm_tracks.append(x)
            else:
                norm = normalize_track(x)
                if norm is not None:
                    norm_tracks.append(norm)

        # In video modes, use play_queue so items load into PLAYLIST_VIDEO instead of PLAYLIST_MUSIC.
        # The compact snapshot freezes the listed order, so a click always plays the listed track.
        ctx_key = ''
        if norm_tracks and list_context and playback_mode != 'audio_only':
            ctx_key = self._store_list_snapshot(list_context, norm_tracks)

        # Hoist localized context menu labels once outside the track loop.
        loc_play_next = self._loc(32118)
        loc_add_queue = self._loc(32119)
        loc_radio = self._loc(32117)
        loc_alt_mode = self._loc(32120 if playback_mode == 'audio_only' else 32121)
        alt_mode = 'always_video' if playback_mode == 'audio_only' else 'audio_only'
        loc_fav_add = self._loc(32123)
        loc_fav_rem = self._loc(32124)
        loc_like = self._loc(32125)
        loc_artist = self._loc(32127)
        loc_album = self._loc(32128)
        loc_lyrics = self._loc(32129)

        base = routes.PLUGIN_BASE
        enc_ctx = quote(ctx_key, safe='') if ctx_key else ''
        batch = []

        for index, track in enumerate(norm_tracks):
            vid = track['video_id']
            play_url = kodi_bridge.track_plugin_url(track)
            play_qs = play_url.split('?', 1)[1] if '?' in play_url else ''
            if ctx_key:
                url = '%splay_queue?ctx=%s&index=%d&%s' % (base, enc_ctx, index, play_qs)
                is_playable = False
            else:
                url = play_url
                is_playable = True
            li = kodi_bridge.build_kodi_listitem(self.xbmcgui, track, url=url, is_playable=is_playable)

            # Reuse play_qs across queue, favorite, rate, alternate-mode, and lyrics context actions.
            cm = [
                (loc_play_next, 'RunPlugin(%squeue_op?op=next&%s)' % (base, play_qs)),
                (loc_add_queue, 'RunPlugin(%squeue_op?op=add&%s)' % (base, play_qs)),
                (loc_radio, 'Container.Update(%sradio/%s)' % (base, vid)),
                (loc_alt_mode, 'RunPlugin(%splay_single?%s&mode=%s)' % (base, play_qs, alt_mode)),
            ]
            if vid in fav_ids:
                cm.append((loc_fav_rem, 'RunPlugin(%smanage?op=remove&list=favorites&id=%s)' % (base, vid)))
            else:
                cm.append((loc_fav_add, 'RunPlugin(%smanage?op=add&list=favorites&id=%s&%s)' % (base, vid, play_qs)))
            if signed_in:
                cm.append((loc_like, 'RunPlugin(%srate?%s&rating=LIKE)' % (base, play_qs)))
            artist_id = track.get('artist_id')
            if artist_id:
                cm.append((loc_artist, 'Container.Update(%sartist/%s)' % (base, artist_id)))
            album_id = track.get('album_id')
            if album_id:
                cm.append((loc_album, 'Container.Update(%salbum/%s)' % (base, album_id)))
            cm.append((loc_lyrics, 'RunPlugin(%slyrics?%s)' % (base, play_qs)))
            li.addContextMenuItems(cm)
            batch.append((url, li, False))

        self._add_batch(handle, batch)

    # --- Route Handlers ---

    def _root(self, handle):
        signed_in = self.oauth.is_signed_in()
        mode = normalize_playback_mode(self._get_setting('playback_mode', 'audio_only'))
        mode_tag = {'audio_only': 'Audio', 'video_when_available': 'Music Video', 'always_video': 'Video'}[mode]

        batch = [
            self._build_dir_entry(self._loc(32100), 'home', icon='DefaultMusicTop100.png'),
            self._build_dir_entry(self._loc(32101), 'quick_picks', icon='DefaultFavourites.png'),
            self._build_dir_entry(self._loc(32102), 'listen_again', icon='DefaultMusicRecentlyPlayed.png'),
        ]
        if signed_in:
            batch.extend((
                self._build_dir_entry(self._loc(32103), 'liked', icon='DefaultMusicSongs.png'),
                self._build_dir_entry(self._loc(32104), 'playlists', icon='DefaultPlaylist.png'),
                self._build_dir_entry(self._loc(32105), 'albums', icon='DefaultMusicAlbums.png'),
                self._build_dir_entry(self._loc(32106), 'artists', icon='DefaultMusicArtists.png'),
            ))
        batch.extend((
            self._build_dir_entry(self._loc(32107), 'charts', icon='DefaultMusicTop100.png'),
            self._build_dir_entry(self._loc(32131), 'new_releases', icon='DefaultMusicRecentlyAdded.png'),
            self._build_dir_entry(self._loc(32108), 'moods', icon='DefaultMusicGenres.png'),
            self._build_dir_entry(self._loc(32109), 'history', icon='DefaultMusicRecentlyPlayed.png'),
            self._build_dir_entry(self._loc(32110), 'favorites', icon='DefaultFavourites.png'),
            self._build_dir_entry(self._loc(32111), 'local_playlists', icon='DefaultPlaylist.png'),
            self._build_dir_entry(self._loc(32112), 'search', icon='DefaultAddonsSearch.png'),
            self._build_dir_entry('%s [%s]' % (self._loc(32122), mode_tag), 'toggle_mode', is_folder=False, icon='DefaultMusicVideos.png'),
            self._build_dir_entry(self._loc(32114), 'cast', icon='DefaultNetwork.png'),
        ))
        if signed_in:
            summary = self.ctrl.get_auth_summary()
            acct = summary.get('account_name') or summary.get('account_handle') or 'Google TV OAuth'
            batch.append(self._build_dir_entry('%s: %s' % (self._loc(32132), acct), 'auth/status', is_folder=False, icon='DefaultUser.png'))
        else:
            batch.append(self._build_dir_entry(self._loc(32115), 'auth/start', is_folder=False, icon='DefaultUser.png'))
        self._add_batch(handle, batch)
        self._end_dir(handle)

    def _home(self, handle):
        batch = [
            self._build_dir_entry(self._loc(32101), 'quick_picks', icon='DefaultFavourites.png'),
            self._build_dir_entry(self._loc(32102), 'listen_again', icon='DefaultMusicRecentlyPlayed.png'),
            self._build_dir_entry(self._loc(32107), 'charts', icon='DefaultMusicTop100.png'),
            self._build_dir_entry(self._loc(32131), 'new_releases', icon='DefaultMusicRecentlyAdded.png'),
        ]
        self._add_batch(handle, batch)
        tracks = self.ctrl.get_quick_picks(limit=25)
        self._add_tracks(handle, tracks, list_context='quick_picks')
        self._end_dir(handle)

    def _resolve_video_id_for_mode(self, audio_vid, title, artist, mode):
        """Return (play_vid, is_video) honoring Audio vs Music Video setting."""
        if mode == 'audio_only':
            return audio_vid, False
        if mode == 'always_video':
            cached = self.store.get_music_video_id(audio_vid)
            if cached:
                return cached, True
            if title and artist:
                try:
                    mv = self.client.find_official_music_video(title, artist, audio_video_id=audio_vid)
                    if mv:
                        self.store.set_music_video_id(audio_vid, mv)
                        return mv, True
                except Exception as exc:
                    self._log('Music video lookup failed: %s' % exc, self.xbmc.LOGWARNING)
            return audio_vid, True
        # video_when_available
        cached = self.store.get_music_video_id(audio_vid)
        if cached is not None:
            return (cached, True) if cached else (audio_vid, False)
        if title and artist:
            try:
                mv = self.client.find_official_music_video(title, artist, audio_video_id=audio_vid)
                self.store.set_music_video_id(audio_vid, mv or '')
                if mv:
                    return mv, True
            except Exception as exc:
                self._log('Music video lookup failed: %s' % exc, self.xbmc.LOGWARNING)
        return audio_vid, False

    def _play(self, handle, params):
        video_id = str(params.get('video_id') or '').strip()
        if not valid_video_id(video_id):
            self._notify('Invalid track ID')
            self.xbmcplugin.setResolvedUrl(handle, False, self.xbmcgui.ListItem())
            return

        title = params.get('title') or video_id
        artist = params.get('artist') or ''
        album = params.get('album') or ''
        thumb = params.get('thumb') or ('https://i.ytimg.com/vi/%s/hqdefault.jpg' % video_id)
        duration = int(params['duration']) if str(params.get('duration') or '').isdigit() else 0
        mode = normalize_playback_mode(params.get('mode') or self._get_setting('playback_mode', 'audio_only'))

        mv_hint = str(params.get('mv_id') or '').strip()
        if valid_video_id(mv_hint) and mv_hint != video_id:
            self.store.set_music_video_id(video_id, mv_hint)

        resolved_vid, want_video = self._resolve_video_id_for_mode(video_id, title, artist, mode)
        track = normalize_track({
            'video_id': video_id,
            'title': title,
            'artist': artist,
            'album': album,
            'duration': duration,
            'thumbnail': thumb,
        })
        track['resolved_video_id'] = resolved_vid

        http_port = self._http_port()
        stream_url = ''
        li = None

        if want_video:
            import dash
            try:
                vinfo = self.client.resolve_video_playback(resolved_vid)
                hdr = _hdr_enabled(self.addon, self.xbmc)
                mpd_xml = dash.manifest(vinfo.get('adaptive_formats') or [], hdr=hdr)
                if mpd_xml and self.home.getProperty('YTM4K.HttpPort'):
                    name = self.manifests.write(resolved_vid, mpd_xml)
                    if name:
                        stream_url = 'http://127.0.0.1:%d/dash/%s' % (http_port, name)
                        li = kodi_bridge.build_kodi_listitem(
                            self.xbmcgui, track, url=stream_url, is_playable=True, is_video=True
                        )
                        li.setMimeType('application/dash+xml')
                        li.setContentLookup(False)
                        li.setProperty('inputstream', 'inputstream.adaptive')
                        ua = (vinfo.get('headers') or {}).get('User-Agent')
                        if ua:
                            li.setProperty('inputstream.adaptive.stream_headers', urlencode({'User-Agent': ua}))
                if li is None and vinfo.get('hls_url'):
                    stream_url = vinfo['hls_url']
                    li = kodi_bridge.build_kodi_listitem(
                        self.xbmcgui, track, url=stream_url, is_playable=True, is_video=True
                    )
                    li.setMimeType('application/vnd.apple.mpegurl')
                    li.setContentLookup(False)
                    li.setProperty('inputstream', 'inputstream.adaptive')
                if li is None and vinfo.get('progressive_url'):
                    stream_url = vinfo['progressive_url']
                    li = kodi_bridge.build_kodi_listitem(
                        self.xbmcgui, track, url=stream_url, is_playable=True, is_video=True
                    )
            except Exception as exc:
                self._log('Video resolve failed for %s (%s); falling back to audio' % (resolved_vid, exc), self.xbmc.LOGWARNING)
                want_video = False

        if li is None:
            want_video = False
            codec = self._get_setting('audio_codec', 'opus')
            if self.home.getProperty('YTM4K.HttpPort'):
                stream_url = 'http://127.0.0.1:%d/audio/%s' % (http_port, video_id)
                li = kodi_bridge.build_kodi_listitem(self.xbmcgui, track, url=stream_url, is_playable=True)
                li.setMimeType('audio/mp4' if codec == 'aac' else 'audio/webm')
                li.setContentLookup(False)
            else:
                try:
                    ainfo = self.client.resolve_audio_stream(video_id, preferred_codec=codec)
                    ua = (ainfo.get('headers') or {}).get('User-Agent') or ''
                    stream_url = ainfo['url'] + ('|' + urlencode({'User-Agent': ua}) if ua else '')
                    li = kodi_bridge.build_kodi_listitem(self.xbmcgui, track, url=stream_url, is_playable=True)
                    if ainfo.get('mime'):
                        li.setMimeType(ainfo['mime'])
                except Exception as exc:
                    self._log('Audio resolve failed for %s: %s' % (video_id, exc), self.xbmc.LOGERROR)
                    self._notify('Playback failed: %s' % exc)
                    self.xbmcplugin.setResolvedUrl(handle, False, self.xbmcgui.ListItem())
                    return

        active_vid = kodi_bridge.active_ytm_video_id(self.xbmc, self.home)
        is_prequeue = bool(active_vid and active_vid != video_id)
        if is_prequeue:
            kodi_bridge.stage_pending_resolve(
                self.home, track, mode, stream_url=stream_url, is_video=want_video
            )
            self.xbmcplugin.setResolvedUrl(handle, True, li)
        else:
            liked = self.store.is_favorite(video_id)
            kodi_bridge.publish_now_playing_properties(
                self.home, track, mode, liked=liked, stream_url=stream_url, is_video=want_video
            )
            self.xbmcplugin.setResolvedUrl(handle, True, li)
            self.store.record_play(track, position=0.0, duration=duration, increment=True)

    def _finish_sign_in(self):
        self.store.cache_delete('home:')
        self.ctrl.sync_auth_settings()
        summary = self.ctrl.verify_account()
        acct = summary.get('account_name') or summary.get('account_handle')
        if acct and summary.get('premium') == 'yes':
            self._notify('Signed in as %s — Premium 256 kbps ready' % acct)
        elif acct:
            self._notify('Signed in as %s' % acct)
        else:
            self._notify('Google TV OAuth signed in')
        self._trigger_library_sync(force=True)
        self.xbmc.executebuiltin('Container.Refresh')

    def _auth_start(self):
        if not self.oauth.is_configured():
            import discovery
            ip = discovery.get_local_ip()
            pin = self.store.get_or_create_setup_pin()
            auth_url = 'http://%s:%d/auth?pin=%s' % (ip, self._http_port(), pin)
            outcome = _show_qr_dialog(
                self.xbmcgui,
                self.profile_dir,
                'Sign in to YouTube Music',
                'Scan QR on your phone to enter Google OAuth credentials and sign in:',
                auth_url,
                code_text='PIN: %s' % pin,
                status_text='This window closes automatically once sign-in finishes...',
                button_label='Cancel',
                poll_fn=lambda: ('done', '') if self.oauth.is_signed_in() else ('pending', ''),
                poll_interval=min(2.0, self._auth_poll_step * 4) if self._auth_poll_step < 0.1 else 2.0,
                poll_step=self._auth_poll_step,
                timeout_sec=600.0,
            )
            if outcome.get('status') == 'done' or self.oauth.is_signed_in():
                self._finish_sign_in()
            return

        try:
            flow = self.oauth.start_device_flow()
        except Exception as exc:
            self._notify('OAuth start failed: %s' % exc)
            return

        verify_url = flow.get('verification_url') or 'https://www.google.com/device'
        user_code = flow.get('user_code') or ''
        device_code = flow.get('device_code') or ''
        interval = max(5, int(flow.get('interval') or 5))
        if self._auth_poll_step < 0.1:
            interval = self._auth_poll_step
        sep = '&' if '?' in verify_url else '?'
        qr_url = ('%s%suser_code=%s' % (verify_url, sep, quote(user_code))) if user_code else verify_url

        def _poll_google():
            try:
                res = self.oauth.poll_device_token(device_code, timeout=4)
            except TypeError:
                res = self.oauth.poll_device_token(device_code)
            status = res.get('status')
            if status == 'ok':
                return 'done', ''
            if status == 'slow_down':
                return 'slow_down', 5
            return 'pending', ''

        outcome = _show_qr_dialog(
            self.xbmcgui,
            self.profile_dir,
            'Sign in to YouTube Music',
            'Scan QR on your phone and tap Allow (closes automatically):',
            qr_url,
            code_text='Code: %s' % user_code,
            display_url=verify_url,
            status_text='Waiting for Google approval...',
            button_label='Cancel',
            poll_fn=_poll_google,
            poll_interval=interval,
            poll_step=self._auth_poll_step,
            timeout_sec=min(300, int(flow.get('expires_in') or 300)),
        )
        if outcome.get('status') == 'done':
            self._finish_sign_in()
        elif outcome.get('status') == 'error' and outcome.get('error'):
            self._notify('OAuth failed: %s' % outcome['error'])
        elif outcome.get('status') == 'timeout':
            self._notify('Sign-in timed out — try again')

    def _cast_menu(self, handle):
        import discovery
        ip = discovery.get_local_ip()
        port = self._http_port()
        batch = [
            self._build_dir_entry(
                '%s (http://%s:%d/)' % (self._loc(32063), ip, port),
                'cast/qr', is_folder=False, icon='DefaultNetwork.png',
            ),
            self._build_dir_entry(
                self._loc(32061), 'cast/link', is_folder=False, icon='DefaultNetwork.png',
            ),
            self._build_dir_entry(
                'Open Sign-In QR (http://%s:%d/auth)' % (ip, port),
                'cast/setup_qr', is_folder=False, icon='DefaultUser.png',
            ),
        ]
        self._add_batch(handle, batch)
        self._end_dir(handle)

    def _cast_link_code(self):
        import lounge
        recv = lounge.LoungeReceiver(self.store, screen_name=self.ctrl.room_name())
        try:
            code = recv.get_pairing_code(force=True)
        except Exception as exc:
            self._notify('TV pairing code failed: %s' % exc)
            return
        _show_qr_dialog(
            self.xbmcgui,
            self.profile_dir,
            'Link with TV Code',
            'In YouTube phone app: Settings -> Watch on TV -> Link with TV code',
            'https://www.youtube.com/pair',
            code_text=code,
        )

    def dispatch(self, url, handle, query_string=''):
        segments, params = routes.parse_route(url, query_string)
        first = segments[0] if segments else ''
        second = segments[1] if len(segments) > 1 else ''

        if not first:
            self._root(handle)
            return

        if first == 'home':
            self._home(handle)
            return

        if first == 'quick_picks':
            self._add_tracks(handle, self.ctrl.get_quick_picks(limit=40), list_context='quick_picks')
            self._end_dir(handle)
            return

        if first == 'listen_again':
            self._add_tracks(handle, self.store.get_listen_again(limit=50), list_context='listen_again')
            self._end_dir(handle)
            return

        if first == 'liked':
            tracks, needs_refresh = self.ctrl.get_liked_songs_cached()
            self._add_tracks(handle, tracks, list_context='liked')
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['lib:liked'], force=False)
            return

        if first == 'playlists':
            self.xbmcplugin.setContent(handle, 'files')
            pls, needs_refresh = self.ctrl.get_library_playlists_cached()
            batch = [
                self._build_dir_entry(
                    pl['title'], 'playlist/' + pl['id'],
                    thumb=pl.get('thumbnail', ''), subtitle=pl.get('subtitle', ''),
                )
                for pl in pls
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['lib:playlists'], force=False)
            return

        if first == 'local_playlists':
            self.xbmcplugin.setContent(handle, 'files')
            batch = [
                self._build_dir_entry(
                    '+ Create Local Playlist', 'manage', is_folder=False,
                    op='create_playlist', icon='DefaultAddSource.png',
                )
            ]
            for pl in self.store.list_local_playlists():
                batch.append(self._build_dir_entry(
                    pl['title'], 'playlist/' + pl['id'],
                    thumb=pl.get('thumbnail', ''), subtitle=pl.get('subtitle', ''),
                ))
            self._add_batch(handle, batch)
            self._end_dir(handle)
            return

        if first == 'albums':
            self.xbmcplugin.setContent(handle, 'albums')
            albums, needs_refresh = self.ctrl.get_library_albums_cached()
            batch = [
                self._build_dir_entry(
                    alb['title'], 'album/' + alb['id'],
                    thumb=alb.get('thumbnail', ''), subtitle=alb.get('subtitle', ''),
                )
                for alb in albums
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['lib:albums'], force=False)
            return

        if first == 'artists':
            self.xbmcplugin.setContent(handle, 'artists')
            artists, needs_refresh = self.ctrl.get_library_artists_cached()
            batch = [
                self._build_dir_entry(
                    art['title'], 'artist/' + art['id'],
                    thumb=art.get('thumbnail', ''), subtitle=art.get('subtitle', ''),
                )
                for art in artists
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['lib:artists'], force=False)
            return

        if first == 'charts':
            data = self.ctrl.get_charts() or {}
            self._add_tracks(handle, data.get('songs') or data.get('videos') or [], list_context='charts')
            self._end_dir(handle)
            return

        if first == 'new_releases':
            self.xbmcplugin.setContent(handle, 'albums')
            data = self.ctrl.get_explore() or {}
            batch = [
                self._build_dir_entry(
                    alb['title'], 'album/' + alb['id'],
                    thumb=alb.get('thumbnail', ''), subtitle=alb.get('subtitle', ''),
                )
                for alb in (data.get('new_releases') or [])
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            return

        if first == 'moods':
            self.xbmcplugin.setContent(handle, 'files')
            data = self.ctrl.get_explore() or {}
            batch = [
                self._build_dir_entry(
                    mood['title'], 'mood_playlists', params=mood['params'], icon='DefaultMusicGenres.png',
                )
                for mood in (data.get('moods') or [])
                if mood.get('params')
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            return

        if first == 'mood_playlists':
            self.xbmcplugin.setContent(handle, 'files')
            pls = self.ctrl.get_mood_playlists(params.get('params', ''))
            batch = [
                self._build_dir_entry(
                    pl['title'], 'playlist/' + pl['id'],
                    thumb=pl.get('thumbnail', ''), subtitle=pl.get('subtitle', ''),
                )
                for pl in pls
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            return

        if first == 'history':
            self._add_tracks(handle, self.store.get_history(limit=200), list_context='history')
            self._end_dir(handle)
            return

        if first == 'favorites':
            self._add_tracks(handle, self.store.get_favorites(limit=500), list_context='favorites')
            self._end_dir(handle)
            return

        if first == 'playlist' and second:
            data, needs_refresh = self.ctrl.get_playlist_cached(second)
            self._add_tracks(handle, data.get('tracks') or [], list_context='playlist:' + second)
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['playlist:' + second], force=False)
            return

        if first == 'album' and second:
            data, needs_refresh = self.ctrl.get_album_cached(second)
            self._add_tracks(handle, data.get('tracks') or [], list_context='album:' + second)
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['album:' + second], force=False)
            return

        if first == 'artist' and second:
            data, needs_refresh = self.ctrl.get_artist_cached(second)
            self._add_folder(handle, self._loc(32116), 'artist_all/' + second, icon='DefaultMusicSongs.png')
            self._add_tracks(handle, data.get('top_songs') or [], list_context='artist_top:' + second)
            batch = [
                self._build_dir_entry(
                    alb['title'], 'album/' + alb['id'],
                    thumb=alb.get('thumbnail', ''), subtitle=alb.get('subtitle', ''),
                )
                for alb in ((data.get('albums') or []) + (data.get('singles') or []))
            ]
            self._add_batch(handle, batch)
            self._end_dir(handle)
            if needs_refresh:
                self._trigger_library_sync(keys=['artist:' + second], force=False)
            return

        if first == 'artist_all' and second:
            key = 'artist_all:' + second
            tracks = self.store.cache_get(key)
            if tracks is None:
                tracks = self.client.get_artist_all_tracks(second)
                if tracks:
                    self.store.cache_set(key, tracks, ttl=86400)
            self._add_tracks(handle, tracks or [], list_context='artist_all:' + second)
            self._end_dir(handle)
            return

        if first == 'radio' and second:
            tracks = self.ctrl.get_radio(second, limit=30)
            self._add_tracks(handle, tracks, list_context='radio:' + second)
            self._end_dir(handle)
            return

        if first == 'search':
            query = (params.get('q') or '').strip()
            filt = params.get('filter') or None
            if not query and second == 'new':
                kb = self.xbmc.Keyboard('', self._loc(32112))
                kb.doModal()
                if not kb.isConfirmed():
                    self._end_dir(handle, succeeded=False)
                    return
                query = kb.getText().strip()
            if not query:
                if filt:
                    self._end_dir(handle)
                    return
                batch = [self._build_dir_entry(self._loc(32113), 'search/new', icon='DefaultAddonsSearch.png')]
                for past in self.store.get_searches(limit=25):
                    batch.append(self._build_dir_entry(past, 'search', q=past, icon='DefaultAddonsSearch.png'))
                self._add_batch(handle, batch)
                self._end_dir(handle)
                return
            res = self.ctrl.search(query, filter_type=filt)
            if filt == 'albums':
                self.xbmcplugin.setContent(handle, 'albums')
            elif filt == 'artists':
                self.xbmcplugin.setContent(handle, 'artists')
            elif filt == 'playlists':
                self.xbmcplugin.setContent(handle, 'files')
            tracks = (res.get('tracks') or []) + (res.get('videos') or [])
            if tracks or filt in ('songs', 'videos', None):
                content = 'musicvideos' if filt == 'videos' else 'songs'
                self._add_tracks(handle, tracks, content=content, list_context='search:%s' % (filt or 'all'))
            alb_prefix = '' if filt == 'albums' else '[Album] '
            art_prefix = '' if filt == 'artists' else '[Artist] '
            pl_prefix = '' if filt == 'playlists' else '[Playlist] '
            folder_batch = []
            for alb in res.get('albums') or []:
                folder_batch.append(self._build_dir_entry(
                    alb_prefix + alb['title'], 'album/' + alb['id'],
                    thumb=alb.get('thumbnail', ''), subtitle=alb.get('subtitle', ''),
                ))
            for art in res.get('artists') or []:
                folder_batch.append(self._build_dir_entry(
                    art_prefix + art['title'], 'artist/' + art['id'],
                    thumb=art.get('thumbnail', ''), subtitle=art.get('subtitle', ''),
                ))
            for pl in res.get('playlists') or []:
                folder_batch.append(self._build_dir_entry(
                    pl_prefix + pl['title'], 'playlist/' + pl['id'],
                    thumb=pl.get('thumbnail', ''), subtitle=pl.get('subtitle', ''),
                ))
            self._add_batch(handle, folder_batch)
            self._end_dir(handle)
            return

        if first == 'play':
            self._play(handle, params)
            return

        if first == 'play_queue':
            ctx_key = params.get('ctx') or ''
            idx = int(params.get('index') or 0) if str(params.get('index') or '').isdigit() else 0
            tracks = None
            if ctx_key.startswith('listctx:'):
                tracks, _ = self.store.cache_get_stale(ctx_key)
            tracks = tracks if isinstance(tracks, list) else []
            # A v0.4.3 URL (for example a Kodi favourite) has no video_id: trust the snapshot for that URL.
            clicked_id = params.get('video_id')
            if idx >= len(tracks) or (clicked_id and tracks[idx].get('video_id') != clicked_id):
                # The snapshot expired and was pruned: play the clicked track from the URL fields.
                clicked = _track_from_params(params)
                if clicked and params.get('mv_id'):
                    clicked['video_counterpart_id'] = params['mv_id']
                tracks = [clicked] if clicked else []
                idx = 0
            if tracks:
                kodi_bridge.play_tracks_fast(
                    self.xbmc, self.xbmcgui, tracks, start_index=idx,
                    playback_mode=self.ctrl.playback_mode(),
                    hand_off=self._hand_off_queue_fill,
                )
            return

        if first == 'play_single':
            vid = params.get('video_id') or ''
            if valid_video_id(vid):
                track = normalize_track({
                    'video_id': vid,
                    'title': params.get('title') or vid,
                    'artist': params.get('artist') or '',
                    'album': params.get('album') or '',
                    'duration': params.get('duration') or 0,
                    'thumbnail': params.get('thumb') or '',
                })
                kodi_bridge.play_tracks_fast(
                    self.xbmc, self.xbmcgui, [track], start_index=0,
                    playback_mode=self.ctrl.playback_mode(),
                    mode_override=params.get('mode') or '',
                )
            return

        if first == 'queue_op':
            track = _track_from_params(params, json_key='track')
            added = kodi_bridge.queue_tracks(
                self.xbmc, self.xbmcgui, [track],
                play_next=(params.get('op') == 'next'),
                playback_mode=self.ctrl.playback_mode(),
            )
            if added:
                self._notify('Queued next' if params.get('op') == 'next' else 'Added to queue')
            return

        if first == 'toggle_mode':
            res = self.ctrl.toggle_playback_mode(reopen=True, hand_off=self._hand_off_queue_fill)
            self._notify('Playback mode: %s' % res['playback_mode'])
            self.xbmc.executebuiltin('Container.Refresh')
            return

        if first == 'rate':
            vid = params.get('video_id') or ''
            rating = str(params.get('rating') or 'LIKE').upper()
            if valid_video_id(vid) and self.oauth.is_signed_in():
                ok = self.client.rate_song(vid, rating)
                if ok:
                    track = _track_from_params(params)
                    self.ctrl.patch_liked_cache(vid, liked=(rating == 'LIKE'), track=track)
                self._notify('Liked on YouTube Music' if ok else 'Could not update like')
            return

        if first == 'lyrics':
            import lyrics as lyrics_mod
            res = lyrics_mod.fetch_lyrics(
                params.get('title') or '',
                params.get('artist') or '',
                album=params.get('album') or '',
                duration=int(params['duration']) if str(params.get('duration') or '').isdigit() else 0,
                store=self.store,
            )
            body = res.get('plain') or res.get('synced') or 'No lyrics found.'
            self.xbmcgui.Dialog().textviewer(
                '%s — %s' % (params.get('title') or 'Lyrics', params.get('artist') or ''),
                body,
            )
            return

        if first == 'manage':
            op = params.get('op') or ''
            lst = params.get('list') or ''
            if op == 'clear':
                if lst == 'history':
                    self.store.clear_history()
                    self._notify('Listen history cleared')
                elif lst == 'searches':
                    self.store.clear_searches()
                    self._notify('Search history cleared')
                elif lst == 'cache':
                    self.store.cache_delete()
                    self._notify('Cache cleared')
            elif op == 'add' and lst == 'favorites':
                track = _track_from_params(params, json_key='item')
                if track:
                    self.store.add_favorite(track)
                    self._notify('Added to Favorites')
            elif op == 'remove' and lst == 'favorites':
                self.store.remove_favorite(params.get('id') or '')
                self._notify('Removed from Favorites')
            elif op == 'create_playlist':
                kb = self.xbmc.Keyboard('', 'New Local Playlist')
                kb.doModal()
                if kb.isConfirmed() and kb.getText().strip():
                    self.store.create_local_playlist(kb.getText().strip())
                    self._notify('Playlist created')
            self.xbmc.executebuiltin('Container.Refresh')
            return

        if first == 'auth':
            if second == 'start':
                self._auth_start()
            elif second == 'logout':
                self.ctrl.sign_out_oauth()
                self._notify('Signed out — switched to signed-out mode')
                self.xbmc.executebuiltin('Container.Refresh')
            elif second == 'status':
                summary = self.ctrl.verify_account()
                self.xbmcgui.Dialog().textviewer(
                    'YTM4K — Account & Experience Status',
                    self.ctrl.format_account_report(summary),
                )
            elif second == 'guide':
                summary = self.ctrl.get_auth_summary()
                self.xbmcgui.Dialog().textviewer(
                    'YTM4K — Signed-Out vs Signed-In',
                    self.ctrl.format_auth_guide(summary),
                )
            elif second == 'clear_credentials':
                confirmed = self.xbmcgui.Dialog().yesno(
                    'Clear OAuth Credentials',
                    'Remove saved Google Cloud TV OAuth Client ID, Client Secret, and sign-in tokens?\n\n'
                    'YTM4K will return to signed-out mode. Local favorites, playlists, and history stay intact.',
                )
                if confirmed:
                    self.ctrl.clear_oauth_credentials()
                    self._notify('Saved OAuth credentials cleared')
                    self.xbmc.executebuiltin('Container.Refresh')
            return

        if first == 'cast':
            import discovery
            ip = discovery.get_local_ip()
            port = self._http_port()
            if not second:
                self._cast_menu(handle)
            elif second == 'qr':
                _show_qr_dialog(
                    self.xbmcgui, self.profile_dir,
                    'YTM4K Web-Cast Remote',
                    'Scan QR on your phone to browse, queue, cast, and switch rooms:',
                    'http://%s:%d/' % (ip, port),
                )
            elif second == 'setup_qr':
                pin = self.store.get_or_create_setup_pin()
                outcome = _show_qr_dialog(
                    self.xbmcgui, self.profile_dir,
                    'Sign in to YouTube Music',
                    'Scan QR on your phone to enter Google OAuth credentials and sign in:',
                    'http://%s:%d/auth?pin=%s' % (ip, port, pin),
                    code_text='PIN: %s' % pin,
                    status_text='This window closes automatically once sign-in finishes...',
                    button_label='Close',
                    poll_fn=lambda: ('done', '') if self.oauth.is_signed_in() else ('pending', ''),
                    poll_interval=2.0,
                    poll_step=self._auth_poll_step,
                    timeout_sec=600.0,
                )
                if outcome.get('status') == 'done':
                    self._finish_sign_in()
            elif second == 'link':
                self._cast_link_code()
            return

        self._root(handle)


def main():
    url = sys.argv[0] if len(sys.argv) > 0 else routes.PLUGIN_BASE
    handle = int(sys.argv[1]) if len(sys.argv) > 1 and str(sys.argv[1]).lstrip('-').isdigit() else -1
    qs = sys.argv[2] if len(sys.argv) > 2 else ''
    addon = xbmcaddon.Addon()
    profile_dir = xbmcvfs.translatePath(addon.getAddonInfo('profile'))
    store = store_mod.Store(profile_dir)
    try:
        YTMPlugin(addon=addon, store=store).dispatch(url, handle, qs)
    finally:
        store.close()


if __name__ == '__main__':
    main()
