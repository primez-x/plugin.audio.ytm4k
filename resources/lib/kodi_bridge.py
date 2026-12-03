# -*- coding: utf-8 -*-
"""
    YTM4K - Kodi JSON-RPC, playlist queue, transport, and Home property bridge.

    Isolates Kodi runtime calls behind small helpers so unit tests run cleanly
    with mock xbmc/xbmcgui modules.

    SPDX-License-Identifier: GPL-2.0-only
"""

import json

from models import normalize_track
import routes


PLAYLIST_MUSIC = 0
PLAYLIST_VIDEO = 1
ADDON_ID = 'plugin.audio.ytm4k'


def jsonrpc(xbmc_mod, method, params=None):
    payload = {'jsonrpc': '2.0', 'id': 1, 'method': method}
    if params is not None:
        payload['params'] = params
    try:
        raw = xbmc_mod.executeJSONRPC(json.dumps(payload))
        parsed = json.loads(raw) if raw else {}
        return parsed.get('result')
    except Exception:
        return None


def get_active_player(xbmc_mod):
    """Return (playerid, 'audio'|'video') for the active player, or (None, '')."""
    players = jsonrpc(xbmc_mod, 'Player.GetActivePlayers')
    if not isinstance(players, list) or not players:
        return None, ''
    for p in players:
        if p.get('type') in ('audio', 'video'):
            return p.get('playerid'), p.get('type')
    return None, ''


def _time_to_seconds(value):
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, dict):
        return 0.0
    try:
        return (
            int(value.get('hours', 0)) * 3600
            + int(value.get('minutes', 0)) * 60
            + int(value.get('seconds', 0))
            + int(value.get('milliseconds', 0)) / 1000.0
        )
    except (TypeError, ValueError):
        return 0.0


def get_volume_state(xbmc_mod):
    """Return (volume, muted) from Kodi Application.GetProperties."""
    volume_info = jsonrpc(xbmc_mod, 'Application.GetProperties', {'properties': ['volume', 'muted']}) or {}
    volume = int(volume_info.get('volume', 80)) if isinstance(volume_info, dict) else 80
    muted = bool(volume_info.get('muted')) if isinstance(volume_info, dict) else False
    return volume, muted


def get_playback_state(xbmc_mod, home_win=None):
    """Inspect active Kodi player and YTM4K Home properties."""
    playerid, ptype = get_active_player(xbmc_mod)
    volume, muted = get_volume_state(xbmc_mod)

    base = {
        'playing': False,
        'paused': False,
        'player_type': ptype,
        'playerid': playerid,
        'position': 0.0,
        'duration': 0.0,
        'queue_index': 0,
        'volume': volume,
        'muted': muted,
        'video_id': home_win.getProperty('YTM4K.CurrentTrackId') if home_win else '',
        'title': home_win.getProperty('YTM4K.CurrentTrackTitle') if home_win else '',
        'artist': home_win.getProperty('YTM4K.CurrentTrackArtist') if home_win else '',
        'album': home_win.getProperty('YTM4K.CurrentTrackAlbum') if home_win else '',
        'thumbnail': home_win.getProperty('YTM4K.CurrentTrackThumb') if home_win else '',
        'liked': (home_win.getProperty('YTM4K.CurrentTrackLiked') == 'true') if home_win else False,
    }
    if playerid is None:
        return base

    props = jsonrpc(
        xbmc_mod,
        'Player.GetProperties',
        {'playerid': playerid, 'properties': ['speed', 'time', 'totaltime', 'position']},
    ) or {}
    item_resp = jsonrpc(
        xbmc_mod,
        'Player.GetItem',
        {'playerid': playerid, 'properties': ['title', 'artist', 'album', 'thumbnail', 'duration', 'file']},
    ) or {}
    item = item_resp.get('item') if isinstance(item_resp, dict) else {}
    if not isinstance(item, dict):
        item = {}

    speed = props.get('speed', 0) if isinstance(props, dict) else 0
    base['playing'] = True
    base['paused'] = (speed == 0)
    base['position'] = _time_to_seconds(props.get('time')) if isinstance(props, dict) else 0.0
    base['duration'] = _time_to_seconds(props.get('totaltime')) if isinstance(props, dict) else 0.0
    base['queue_index'] = int(props.get('position') or 0) if isinstance(props, dict) else 0
    if item.get('title') and not base['title']:
        base['title'] = item['title']
    artists = item.get('artist')
    if isinstance(artists, list) and artists and not base['artist']:
        base['artist'] = ', '.join(str(a) for a in artists)
    if item.get('album') and not base['album']:
        base['album'] = item['album']
    return base


def playlist_id_for_mode(playback_mode):
    return PLAYLIST_VIDEO if playback_mode in ('video_when_available', 'always_video') else PLAYLIST_MUSIC


def track_plugin_url(track, mode_override=''):
    norm = normalize_track(track)
    if norm is None:
        return ''
    return routes.build_url(
        routes.PLUGIN_BASE,
        'play',
        video_id=norm['video_id'],
        title=norm['title'],
        artist=norm['artist'],
        album=norm['album'],
        duration=norm['duration'] or '',
        thumb=norm['thumbnail'],
        mode=mode_override,
    )


def build_kodi_listitem(xbmcgui_mod, track, url='', is_playable=True, is_video=False):
    """Build a Kodi ListItem with consistent art and Music or MusicVideo tags."""
    norm = normalize_track(track) or {}
    label = norm.get('title') or 'Unknown Track'
    li = xbmcgui_mod.ListItem(label=label, label2=norm.get('artist') or '', path=url)
    art = {}
    if norm.get('thumbnail'):
        art['thumb'] = norm['thumbnail']
        art['icon'] = norm['thumbnail']
        art['poster'] = norm['thumbnail']
    if norm.get('fanart') or norm.get('thumbnail'):
        art['fanart'] = norm.get('fanart') or norm.get('thumbnail')
    if art:
        li.setArt(art)
    if is_playable:
        li.setProperty('IsPlayable', 'true')
    if is_video:
        try:
            vtag = li.getVideoInfoTag()
            vtag.setMediaType('musicvideo')
            vtag.setTitle(norm.get('title') or '')
            if norm.get('artist'):
                vtag.setArtists([a.strip() for a in norm['artist'].split(',') if a.strip()])
            if norm.get('album'):
                vtag.setAlbum(norm['album'])
            if norm.get('duration'):
                vtag.setDuration(int(norm['duration']))
            if norm.get('year'):
                vtag.setYear(int(norm['year']))
        except Exception:
            pass
    else:
        try:
            tag = li.getMusicInfoTag()
            tag.setTitle(norm.get('title') or '')
            if norm.get('artist'):
                tag.setArtist(norm['artist'])
            if norm.get('album'):
                tag.setAlbum(norm['album'])
            if norm.get('duration'):
                tag.setDuration(int(norm['duration']))
            if norm.get('year'):
                tag.setYear(int(norm['year']))
            if norm.get('track_number'):
                tag.setTrack(int(norm['track_number']))
        except Exception:
            pass
    return li


def play_tracks_fast(xbmc_mod, xbmcgui_mod, tracks, start_index=0, playback_mode='audio_only', mode_override=''):
    """Fast-start playback: clear playlist, add items, start at start_index."""
    norm_list = [t for t in (normalize_track(x) for x in (tracks or [])) if t is not None]
    if not norm_list:
        return False
    idx = max(0, min(int(start_index), len(norm_list) - 1))
    effective_mode = mode_override or playback_mode
    want_video = effective_mode in ('video_when_available', 'always_video')
    pl_id = playlist_id_for_mode(effective_mode)

    # Stop an opposite player type cleanly so PAPlayer does not hijack a VideoPlayer DASH item.
    active_pid, active_type = get_active_player(xbmc_mod)
    if active_pid is not None and ((want_video and active_type == 'audio') or (not want_video and active_type == 'video')):
        execute_transport(xbmc_mod, 'stop')

    playlist = xbmc_mod.PlayList(pl_id)
    playlist.clear()
    for track in norm_list:
        url = track_plugin_url(track, mode_override=mode_override)
        li = build_kodi_listitem(xbmcgui_mod, track, url=url, is_playable=True, is_video=want_video)
        playlist.add(url, li)
    xbmc_mod.Player().play(playlist, startpos=idx)
    return True


def queue_tracks(xbmc_mod, xbmcgui_mod, tracks, play_next=False, playback_mode='audio_only'):
    """Append or insert tracks next in the active playlist."""
    norm_list = [t for t in (normalize_track(x) for x in (tracks or [])) if t is not None]
    if not norm_list:
        return 0
    playerid, ptype = get_active_player(xbmc_mod)
    pl_id = PLAYLIST_VIDEO if ptype == 'video' else (
        PLAYLIST_MUSIC if ptype == 'audio' else playlist_id_for_mode(playback_mode)
    )
    playlist = xbmc_mod.PlayList(pl_id)
    insert_pos = -1
    if play_next and playerid is not None:
        state = get_playback_state(xbmc_mod)
        insert_pos = state['queue_index'] + 1
    added = 0
    for track in norm_list:
        url = track_plugin_url(track)
        li = build_kodi_listitem(xbmcgui_mod, track, url=url, is_playable=True)
        if play_next and insert_pos >= 0:
            playlist.add(url, li, index=insert_pos + added)
        else:
            playlist.add(url, li)
        added += 1
    return added


def get_queue_items(xbmc_mod, playback_mode='audio_only', start=0, limit=100):
    """Return normalized queue items for [start, start+limit) from the active playlist."""
    _pid, ptype = get_active_player(xbmc_mod)
    pl_id = PLAYLIST_VIDEO if ptype == 'video' else (
        PLAYLIST_MUSIC if ptype == 'audio' else playlist_id_for_mode(playback_mode)
    )
    start_idx = max(0, int(start))
    end_idx = start_idx + max(1, int(limit))
    resp = jsonrpc(
        xbmc_mod,
        'Playlist.GetItems',
        {
            'playlistid': pl_id,
            'limits': {'start': start_idx, 'end': end_idx},
            'properties': ['title', 'artist', 'album', 'duration', 'thumbnail', 'file'],
        },
    )
    items = (resp or {}).get('items') if isinstance(resp, dict) else []
    out = []
    for raw in items or []:
        file_url = raw.get('file') or ''
        _segs, params = routes.parse_route(file_url)
        vid = params.get('video_id') or ''
        artists = raw.get('artist')
        artist = ', '.join(artists) if isinstance(artists, list) else str(artists or params.get('artist') or '')
        out.append({
            'video_id': vid,
            'title': raw.get('title') or params.get('title') or raw.get('label') or 'Track',
            'artist': artist,
            'album': raw.get('album') or params.get('album') or '',
            'duration': int(raw.get('duration') or 0),
            'thumbnail': raw.get('thumbnail') or params.get('thumb') or '',
            'file': file_url,
        })
    return out


def get_next_queue_item(xbmc_mod, current_index, playback_mode='audio_only'):
    """Fetch only [current_index+1, current_index+2) so large playlists never truncate."""
    if current_index is None or int(current_index) < 0:
        return None
    items = get_queue_items(xbmc_mod, playback_mode=playback_mode, start=int(current_index) + 1, limit=1)
    return items[0] if items else None


def remove_queue_item(xbmc_mod, index, playback_mode='audio_only'):
    _pid, ptype = get_active_player(xbmc_mod)
    pl_id = PLAYLIST_VIDEO if ptype == 'video' else (
        PLAYLIST_MUSIC if ptype == 'audio' else playlist_id_for_mode(playback_mode)
    )
    jsonrpc(xbmc_mod, 'Playlist.Remove', {'playlistid': pl_id, 'position': int(index)})
    return True


def clear_queue(xbmc_mod, playback_mode='audio_only'):
    for pl_id in (PLAYLIST_MUSIC, PLAYLIST_VIDEO):
        jsonrpc(xbmc_mod, 'Playlist.Clear', {'playlistid': pl_id})
    return True


def execute_transport(xbmc_mod, action, seconds=None, level=None, muted=None):
    if action == 'volume' and level is not None:
        clamped = max(0, min(100, int(round(float(level)))))
        res = jsonrpc(xbmc_mod, 'Application.SetVolume', {'volume': clamped})
        actual = int(res) if isinstance(res, (int, float)) and not isinstance(res, bool) else clamped
        return {'ok': True, 'volume': actual}
    if action == 'mute' and muted is not None:
        flag = bool(muted)
        res = jsonrpc(xbmc_mod, 'Application.SetMute', {'mute': flag})
        actual = bool(res) if isinstance(res, bool) else flag
        return {'ok': True, 'muted': actual}
    playerid, _ptype = get_active_player(xbmc_mod)
    if playerid is None:
        return {'ok': False, 'error': 'No active player'}
    if action == 'play_pause':
        jsonrpc(xbmc_mod, 'Player.PlayPause', {'playerid': playerid})
    elif action == 'play':
        jsonrpc(xbmc_mod, 'Player.PlayPause', {'playerid': playerid, 'play': True})
    elif action == 'pause':
        jsonrpc(xbmc_mod, 'Player.PlayPause', {'playerid': playerid, 'play': False})
    elif action == 'stop':
        jsonrpc(xbmc_mod, 'Player.Stop', {'playerid': playerid})
    elif action == 'next':
        jsonrpc(xbmc_mod, 'Player.GoTo', {'playerid': playerid, 'to': 'next'})
    elif action == 'previous':
        jsonrpc(xbmc_mod, 'Player.GoTo', {'playerid': playerid, 'to': 'previous'})
    elif action == 'seek' and seconds is not None:
        sec = max(0, int(float(seconds)))
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        jsonrpc(
            xbmc_mod,
            'Player.Seek',
            {'playerid': playerid, 'value': {'time': {'hours': h, 'minutes': m, 'seconds': s, 'milliseconds': 0}}},
        )
    else:
        return {'ok': False, 'error': 'Unknown action'}
    return {'ok': True, 'action': action}


def publish_now_playing_properties(home_win, track, playback_mode, liked=False,
                                   stream_url='', is_video=False, next_track=None):
    """Expose YTM4K.* Home window properties for skin OSD hooks."""
    if home_win is None:
        return
    if track:
        home_win.setProperty('YTM4K.CurrentTrackId', str(track.get('video_id') or ''))
        home_win.setProperty('YTM4K.CurrentTrackTitle', str(track.get('title') or ''))
        home_win.setProperty('YTM4K.CurrentTrackArtist', str(track.get('artist') or ''))
        home_win.setProperty('YTM4K.CurrentTrackAlbum', str(track.get('album') or ''))
        home_win.setProperty('YTM4K.CurrentTrackThumb', str(track.get('thumbnail') or ''))
        home_win.setProperty('YTM4K.ArtistFanartCurrent', str(track.get('fanart') or track.get('thumbnail') or ''))
        home_win.setProperty('YTM4K.CurrentTrackLiked', 'true' if liked else '')
    else:
        for prop in (
            'YTM4K.CurrentTrackId', 'YTM4K.CurrentTrackTitle', 'YTM4K.CurrentTrackArtist',
            'YTM4K.CurrentTrackAlbum', 'YTM4K.CurrentTrackThumb', 'YTM4K.ArtistFanartCurrent',
            'YTM4K.CurrentTrackLiked', 'YTM4K.StreamUrl', 'YTM4K.VideoId', 'YTM4K.IsVideo',
        ):
            home_win.clearProperty(prop)
    home_win.setProperty('YTM4K.PlaybackMode', str(playback_mode or 'audio_only'))
    if stream_url:
        home_win.setProperty('YTM4K.StreamUrl', str(stream_url))
    if track and track.get('video_id'):
        home_win.setProperty('YTM4K.VideoId', str(track.get('resolved_video_id') or track['video_id']))
        home_win.setProperty('YTM4K.IsVideo', 'true' if is_video else '')

    if next_track:
        home_win.setProperty('YTM4K.NextTrackAvailable', 'true')
        home_win.setProperty('YTM4K.NextTrackTitle', str(next_track.get('title') or ''))
        home_win.setProperty('YTM4K.NextTrackArtist', str(next_track.get('artist') or ''))
        home_win.setProperty('YTM4K.NextTrackAlbum', str(next_track.get('album') or ''))
        home_win.setProperty('YTM4K.NextTrackThumb', str(next_track.get('thumbnail') or ''))
        home_win.setProperty('YTM4K.NextTrackFanart', str(next_track.get('fanart') or next_track.get('thumbnail') or ''))
    else:
        for prop in (
            'YTM4K.NextTrackAvailable', 'YTM4K.NextTrackTitle', 'YTM4K.NextTrackArtist',
            'YTM4K.NextTrackAlbum', 'YTM4K.NextTrackThumb', 'YTM4K.NextTrackFanart',
        ):
            home_win.clearProperty(prop)
