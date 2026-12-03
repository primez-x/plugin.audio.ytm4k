# -*- coding: utf-8 -*-
"""
    YTM4K - Shared runtime controller used by Web-Cast, Lounge, and Service.

    Connects Store, OAuthManager, YTMClient, Lyrics, and KodiBridge behind
    a single thread-safe API so Web-Cast HTTP endpoints and YouTube Lounge
    commands behave identically to Kodi UI actions.

    SPDX-License-Identifier: GPL-2.0-only
"""

import threading

import kodi_bridge
import lyrics as lyrics_mod
from models import (
    normalize_playback_mode,
    normalize_track,
    valid_video_id,
)


HOME_TTL = 900
CHARTS_TTL = 6 * 3600
CATALOG_TTL = 3600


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
        st['room_name'] = self.room_name()
        st['playback_mode'] = self.playback_mode()
        st['signed_in'] = self.oauth.is_signed_in()
        st['oauth_configured'] = self.oauth.is_configured()
        vid = st.get('video_id') or ''
        if vid:
            st['liked'] = st.get('liked') or self.store.is_favorite(vid)
        return st

    def get_setup_status(self):
        creds = self.store.load_oauth()
        return {
            'room_name': self.room_name(),
            'playback_mode': self.playback_mode(),
            'audio_codec': self.get_setting('audio_codec', 'opus'),
            'signed_in': self.oauth.is_signed_in(),
            'oauth_configured': self.oauth.is_configured(),
            'has_client_id': bool(creds.get('client_id') or self.get_setting('oauth_client_id', '')),
        }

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
            try:
                out['liked_songs'] = self.client.get_liked_songs(limit=100)
            except Exception as exc:
                self._log('Library liked songs failed: %s' % exc)
            try:
                cloud_pls = self.client.get_library_playlists(limit=50)
                out['playlists'] = cloud_pls + out['playlists']
            except Exception as exc:
                self._log('Library playlists failed: %s' % exc)
            try:
                out['albums'] = self.client.get_library_albums(limit=50)
            except Exception as exc:
                self._log('Library albums failed: %s' % exc)
            try:
                out['artists'] = self.client.get_library_artists(limit=50)
            except Exception as exc:
                self._log('Library artists failed: %s' % exc)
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
        data = self.client.get_playlist(pid, limit=200)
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
        # Never write client_secret into Kodi's non-0600 settings.xml.
        self.set_setting('oauth_client_id', client_id)
        self.set_setting('oauth_client_secret', '')
        self.oauth._client_id = client_id
        self.oauth._client_secret = client_secret
        return {'ok': True, 'oauth_configured': True}

    def start_oauth_device_flow(self):
        return self.oauth.start_device_flow()

    def poll_oauth_device_flow(self, device_code):
        if not device_code:
            raise ValueError('device_code is required')
        res = self.oauth.poll_device_token(device_code)
        status = res.get('status') or 'pending'
        if status == 'ok':
            self.store.cache_delete('home:')
        # Never expose access_token or refresh_token over LAN HTTP.
        return {'status': status}

    def sign_out_oauth(self):
        self.oauth.sign_out()
        self.store.cache_delete('home:')
        return {'ok': True, 'signed_in': False}

    def update_settings(self, data):
        if data.get('room_name'):
            self.set_setting('room_name', str(data['room_name']).strip()[:64])
        if data.get('playback_mode'):
            self.set_playback_mode(data['playback_mode'], reopen=False)
        if data.get('audio_codec') in ('opus', 'aac'):
            self.set_setting('audio_codec', data['audio_codec'])
        return self.get_setup_status()
