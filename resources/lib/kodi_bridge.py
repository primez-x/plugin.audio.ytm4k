# -*- coding: utf-8 -*-
"""
    YTM4K - Kodi JSON-RPC, playlist queue, transport, and Home property bridge.

    Isolates Kodi runtime calls behind small helpers so unit tests run cleanly
    with mock xbmc/xbmcgui modules.

    SPDX-License-Identifier: GPL-2.0-only
"""

import json
import threading
import time
from urllib.parse import quote_plus, urlparse

from models import normalize_track, valid_video_id
import routes


PLAYLIST_MUSIC = 0
PLAYLIST_VIDEO = 1
ADDON_ID = 'plugin.audio.ytm4k'
PENDING_RESOLVE_PROP = 'YTM4K.PendingResolve'
PLAY_GEN_PROP = 'YTM4K.PlayGen'
# Value 'generation|heartbeat' while a background fill appends the rest of a started playlist.
PLAY_FILL_PROP = 'YTM4K.PlayFill'
FAST_PLAY_THRESHOLD = 40
FILL_BATCH = 25
# A fill heartbeat older than this means the fill thread died; queue appends stop waiting.
FILL_STALE_SECONDS = 3.0
# Store cache key prefix of the tracks a plugin invocation hands to the service for the background fill.
QUEUE_FILL_KEY_PREFIX = 'queuefill:'
_PLAY_LOCK = threading.Lock()


def ytm_track_from_url(url):
    """Parse a YTM4K plugin://.../play URL into track metadata, or None."""
    raw = str(url or '')
    if not raw.startswith(routes.PLUGIN_BASE):
        return None
    segs, params = routes.parse_route(raw)
    if not segs or segs[0] != 'play':
        return None
    vid = str(params.get('video_id') or '').strip()
    if not valid_video_id(vid):
        return None
    dur_raw = str(params.get('duration') or '')
    return {
        'video_id': vid,
        'title': params.get('title') or vid,
        'artist': params.get('artist') or '',
        'album': params.get('album') or '',
        'duration': int(dur_raw) if dur_raw.isdigit() else 0,
        'thumbnail': params.get('thumb') or '',
    }


def _pending_resolve(home_win):
    if home_win is None:
        return {}
    raw = home_win.getProperty(PENDING_RESOLVE_PROP) or ''
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def stage_pending_resolve(home_win, track, playback_mode, stream_url='', is_video=False):
    """Stage resolved track metadata until Kodi actually starts playing that track."""
    if home_win is None or not track or not track.get('video_id'):
        return
    payload = {
        'video_id': str(track['video_id']),
        'track': dict(track),
        'mode': str(playback_mode or 'audio_only'),
        'stream_url': str(stream_url or ''),
        'is_video': bool(is_video),
    }
    home_win.setProperty(PENDING_RESOLVE_PROP, json.dumps(payload, separators=(',', ':')))


def consume_pending_resolve(home_win, video_id):
    """Pop staged resolve metadata matching video_id, or return None."""
    if home_win is None or not video_id:
        return None
    data = _pending_resolve(home_win)
    if data.get('video_id') == video_id:
        home_win.clearProperty(PENDING_RESOLVE_PROP)
        return data
    return None


def ytm_stream_video_id(url, home_win=None):
    """Extract the video ID from a local YTM4K /audio/<vid> proxy URL, or ''."""
    if home_win is None:
        return ''
    http_port = home_win.getProperty('YTM4K.HttpPort') or ''
    if not http_port.isdigit():
        return ''
    raw = str(url or '')
    if not raw.startswith('http://127.0.0.1:'):
        return ''
    parsed = urlparse(raw)
    if parsed.hostname != '127.0.0.1' or parsed.port != int(http_port):
        return ''
    if parsed.path.startswith('/audio/'):
        vid = parsed.path[len('/audio/'):].strip('/')
        if valid_video_id(vid):
            return vid
    return ''


def is_ytm_stream(url, home_win=None):
    """True when url belongs to YTM4K (plugin play URL, local proxy/DASH, or staged stream)."""
    raw = str(url or '')
    if not raw:
        return False
    if ytm_track_from_url(raw) is not None:
        return True
    if ytm_stream_video_id(raw, home_win):
        return True
    if home_win is not None:
        expected = home_win.getProperty('YTM4K.StreamUrl') or ''
        if expected and raw == expected:
            return True
        pending = _pending_resolve(home_win)
        if pending.get('stream_url') and raw == pending['stream_url']:
            return True
        http_port = home_win.getProperty('YTM4K.HttpPort') or ''
        if http_port.isdigit() and raw.startswith('http://127.0.0.1:%s/dash/' % http_port):
            return True
    return False


def active_ytm_video_id(xbmc_mod, home_win=None):
    """Return the video_id of the YTM4K track Kodi is currently playing, or ''."""
    playing_file = ''
    try:
        player = xbmc_mod.Player()
        is_playing = getattr(player, 'isPlaying', None)
        if callable(is_playing):
            if not is_playing():
                return ''
            playing_file = player.getPlayingFile() or ''
    except RuntimeError:
        playing_file = ''

    url_track = ytm_track_from_url(playing_file)
    if url_track:
        return url_track['video_id']
    stream_vid = ytm_stream_video_id(playing_file, home_win)
    if stream_vid:
        return stream_vid
    if playing_file and is_ytm_stream(playing_file, home_win):
        pending = _pending_resolve(home_win)
        if pending.get('stream_url') and playing_file == pending['stream_url']:
            return str(pending.get('video_id') or '')
        return str(home_win.getProperty('YTM4K.CurrentTrackId') or '') if home_win else ''

    playerid, _ptype = get_active_player(xbmc_mod)
    if playerid is None:
        return ''
    item_resp = jsonrpc(xbmc_mod, 'Player.GetItem', {'playerid': playerid, 'properties': ['file']}) or {}
    item = item_resp.get('item') if isinstance(item_resp, dict) else {}
    item_file = str(item.get('file') or '') if isinstance(item, dict) else ''
    url_track = ytm_track_from_url(item_file)
    if url_track:
        return url_track['video_id']
    return ''


def jsonrpc(xbmc_mod, method, params=None):
    payload = {'jsonrpc': '2.0', 'id': 1, 'method': method}
    if params is not None:
        payload['params'] = params
    try:
        raw = xbmc_mod.executeJSONRPC(json.dumps(payload, separators=(',', ':')))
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


def build_playback_state(
    home_win,
    playing_file='',
    playerid=None,
    ptype='',
    playing=False,
    paused=False,
    position=0.0,
    duration=0.0,
    queue_index=0,
    volume=80,
    muted=False,
    item=None,
):
    """Assemble normalized playback state from Kodi player properties, item, and Home window."""
    base = {
        'playing': bool(playing),
        'is_ytm': False,
        'paused': bool(paused),
        'player_type': ptype or '',
        'playerid': playerid,
        'position': float(position or 0.0),
        'duration': float(duration or 0.0),
        'queue_index': int(queue_index or 0),
        'volume': int(volume),
        'muted': bool(muted),
        'video_id': home_win.getProperty('YTM4K.CurrentTrackId') if home_win else '',
        'title': home_win.getProperty('YTM4K.CurrentTrackTitle') if home_win else '',
        'artist': home_win.getProperty('YTM4K.CurrentTrackArtist') if home_win else '',
        'album': home_win.getProperty('YTM4K.CurrentTrackAlbum') if home_win else '',
        'thumbnail': home_win.getProperty('YTM4K.CurrentTrackThumb') if home_win else '',
        'liked': (home_win.getProperty('YTM4K.CurrentTrackLiked') == 'true') if home_win else False,
    }
    if not playing:
        return base

    item = item if isinstance(item, dict) else {}
    artists = item.get('artist')
    item_artist = ', '.join(str(a) for a in artists) if isinstance(artists, list) else str(artists or '')
    item_file = str(item.get('file') or '')
    pf = str(playing_file or '')

    url_track = ytm_track_from_url(item_file) or ytm_track_from_url(pf)
    stream_vid = ytm_stream_video_id(pf, home_win) or ytm_stream_video_id(item_file, home_win)
    is_ytm = bool(url_track or stream_vid or is_ytm_stream(pf, home_win) or is_ytm_stream(item_file, home_win))
    base['is_ytm'] = is_ytm

    if is_ytm:
        pending = _pending_resolve(home_win)
        vid = (
            (url_track['video_id'] if url_track else '')
            or stream_vid
            or (str(pending.get('video_id') or '') if pending and pf and pf == pending.get('stream_url') else '')
            or (home_win.getProperty('YTM4K.CurrentTrackId') if home_win else '')
        )
        home_matches = bool(home_win and vid and home_win.getProperty('YTM4K.CurrentTrackId') == vid)
        pending_track = (
            pending.get('track')
            if (pending and pending.get('video_id') == vid and isinstance(pending.get('track'), dict))
            else {}
        )
        base['video_id'] = vid
        base['title'] = (
            (home_win.getProperty('YTM4K.CurrentTrackTitle') if home_matches else '')
            or item.get('title')
            or pending_track.get('title')
            or (url_track['title'] if url_track else '')
            or vid
        )
        base['artist'] = (
            (home_win.getProperty('YTM4K.CurrentTrackArtist') if home_matches else '')
            or item_artist
            or pending_track.get('artist')
            or (url_track['artist'] if url_track else '')
        )
        base['album'] = (
            (home_win.getProperty('YTM4K.CurrentTrackAlbum') if home_matches else '')
            or item.get('album')
            or pending_track.get('album')
            or (url_track['album'] if url_track else '')
        )
        base['thumbnail'] = (
            (home_win.getProperty('YTM4K.CurrentTrackThumb') if home_matches else '')
            or pending_track.get('thumbnail')
            or (url_track['thumbnail'] if url_track else '')
            or item.get('thumbnail')
            or ''
        )
        base['liked'] = (home_win.getProperty('YTM4K.CurrentTrackLiked') == 'true') if home_matches else False
    else:
        base['video_id'] = ''
        base['title'] = item.get('title') or ''
        base['artist'] = item_artist
        base['album'] = item.get('album') or ''
        base['thumbnail'] = item.get('thumbnail') or ''
        base['liked'] = False
    return base


def get_playback_state(xbmc_mod, home_win=None, playing_file=None, volume_state=None):
    """Inspect active Kodi player and YTM4K Home properties."""
    playerid, ptype = get_active_player(xbmc_mod)
    if volume_state is not None:
        volume, muted = volume_state
    else:
        volume, muted = get_volume_state(xbmc_mod)

    if playerid is None:
        return build_playback_state(
            home_win, playing_file=playing_file, playerid=None, ptype=ptype,
            playing=False, volume=volume, muted=muted,
        )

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
    speed = props.get('speed', 0) if isinstance(props, dict) else 0
    return build_playback_state(
        home_win,
        playing_file=playing_file,
        playerid=playerid,
        ptype=ptype,
        playing=True,
        paused=(speed == 0),
        position=_time_to_seconds(props.get('time')) if isinstance(props, dict) else 0.0,
        duration=_time_to_seconds(props.get('totaltime')) if isinstance(props, dict) else 0.0,
        queue_index=int(props.get('position') or 0) if isinstance(props, dict) else 0,
        volume=volume,
        muted=muted,
        item=item,
    )


def playlist_id_for_mode(playback_mode):
    return PLAYLIST_VIDEO if playback_mode in ('video_when_available', 'always_video') else PLAYLIST_MUSIC


def _fast_track(track):
    if isinstance(track, dict) and track.get('type') == 'track' and track.get('video_id'):
        return track
    return normalize_track(track)


def make_listitem(xbmcgui_mod, label='', label2='', path=''):
    """Create a Kodi ListItem with offscreen=True, falling back if test stubs omit offscreen."""
    try:
        return xbmcgui_mod.ListItem(label=label, label2=label2, path=path, offscreen=True)
    except TypeError:
        return xbmcgui_mod.ListItem(label=label, label2=label2, path=path)


def track_plugin_url(track, mode_override=''):
    norm = _fast_track(track)
    if norm is None:
        return ''
    mv_id = norm.get('video_counterpart_id') or ''
    if mv_id == norm['video_id'] or not valid_video_id(mv_id):
        mv_id = ''
    parts = ['video_id=' + quote_plus(str(norm['video_id']))]
    title = norm.get('title')
    if title:
        parts.append('title=' + quote_plus(str(title)))
    artist = norm.get('artist')
    if artist:
        parts.append('artist=' + quote_plus(str(artist)))
    album = norm.get('album')
    if album:
        parts.append('album=' + quote_plus(str(album)))
    duration = norm.get('duration')
    if duration:
        parts.append('duration=' + str(duration))
    thumb = norm.get('thumbnail')
    if thumb:
        parts.append('thumb=' + quote_plus(str(thumb)))
    if mode_override:
        parts.append('mode=' + quote_plus(str(mode_override)))
    if mv_id:
        parts.append('mv_id=' + quote_plus(str(mv_id)))
    return routes.PLUGIN_BASE + 'play?' + '&'.join(parts)


def build_kodi_listitem(xbmcgui_mod, track, url='', is_playable=True, is_video=False):
    """Build a Kodi ListItem with consistent art and Music or MusicVideo tags."""
    norm = _fast_track(track) or {}
    label = norm.get('title') or 'Unknown Track'
    li = make_listitem(xbmcgui_mod, label=label, label2=norm.get('artist') or '', path=url)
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


def _add_tracks(xbmcgui_mod, playlist, chunk, stale, mode_override, want_video):
    """Append chunk in order; return False when a newer play request took over the playlist."""
    for track in chunk:
        if stale():
            return False
        url = track_plugin_url(track, mode_override=mode_override)
        playlist.add(url, build_kodi_listitem(xbmcgui_mod, track, url=url, is_playable=True, is_video=want_video))
    return True


def _generation_stale(home_win, gen):
    return lambda: home_win is not None and (home_win.getProperty(PLAY_GEN_PROP) or '') != gen


def play_tracks_fast(xbmc_mod, xbmcgui_mod, tracks, start_index=0, playback_mode='audio_only', mode_override='',
                     hand_off=None):
    """Fast-start playback: clear playlist, add items in list order, start at start_index.

    Uses a shared Home window generation token so concurrent invocations across
    Kodi Python interpreters abort stale loops instead of interleaving items.
    For large lists (> FAST_PLAY_THRESHOLD), adds tracks up to start_index,
    starts playback at once, and appends the remaining tracks in background
    batches. The playlist keeps the exact list order, so Previous works and
    remote queue indexes match.

    hand_off(spec, tracks) may take the remaining tracks for fill_playlist() in
    another interpreter (the service) and return True; a plugin invocation then
    ends at once, so Kodi can reuse the interpreter.
    """
    norm_list = [t for t in (_fast_track(x) for x in (tracks or [])) if t is not None]
    if not norm_list:
        return False
    idx = max(0, min(int(start_index), len(norm_list) - 1))
    effective_mode = mode_override or playback_mode
    want_video = effective_mode in ('video_when_available', 'always_video')
    pl_id = playlist_id_for_mode(effective_mode)

    home_win = None
    gen = ''
    try:
        home_win = xbmcgui_mod.Window(10000)
        gen = '%.6f-%d' % (time.time(), threading.get_ident())
        home_win.setProperty(PLAY_GEN_PROP, gen)
    except Exception:
        home_win = None
    stale = _generation_stale(home_win, gen)

    if len(norm_list) <= FAST_PLAY_THRESHOLD:
        head, deferred = norm_list, []
    else:
        head, deferred = norm_list[:idx + 1], norm_list[idx + 1:]

    with _PLAY_LOCK:
        # Stop an opposite player type cleanly so PAPlayer does not hijack a VideoPlayer DASH item.
        active_pid, active_type = get_active_player(xbmc_mod)
        if active_pid is not None and ((want_video and active_type == 'audio') or (not want_video and active_type == 'video')):
            execute_transport(xbmc_mod, 'stop')

        playlist = xbmc_mod.PlayList(pl_id)
        unshuffle = getattr(playlist, 'unshuffle', None)
        if callable(unshuffle):
            try:
                unshuffle()
            except Exception:
                pass
        playlist.clear()

        if not _add_tracks(xbmcgui_mod, playlist, head, stale, mode_override, want_video) or stale():
            return False
        if deferred and home_win is not None:
            home_win.setProperty(PLAY_FILL_PROP, '%s|%.3f' % (gen, time.time()))
        xbmc_mod.Player().play(playlist, startpos=idx)

    if deferred:
        spec = {'gen': gen, 'playlist': pl_id, 'mode_override': mode_override, 'video': want_video}
        if home_win is None or hand_off is None or not hand_off(spec, deferred):
            threading.Thread(
                target=fill_playlist,
                args=(xbmc_mod, xbmcgui_mod, home_win, deferred, gen, pl_id, mode_override, want_video),
                name='ytm4k-queue-fill', daemon=True,
            ).start()
    return True


def fill_playlist(xbmc_mod, xbmcgui_mod, home_win, tracks, gen, pl_id, mode_override='', want_video=False):
    """Append the rest of a started list in FILL_BATCH batches while generation gen owns the playlist."""
    stale = _generation_stale(home_win, gen)
    try:
        for start in range(0, len(tracks), FILL_BATCH):
            if home_win is not None and not stale():
                home_win.setProperty(PLAY_FILL_PROP, '%s|%.3f' % (gen, time.time()))
            with _PLAY_LOCK:
                if not _add_tracks(xbmcgui_mod, xbmc_mod.PlayList(pl_id), tracks[start:start + FILL_BATCH],
                                   stale, mode_override, want_video):
                    return
    finally:
        if home_win is not None and (home_win.getProperty(PLAY_FILL_PROP) or '').split('|', 1)[0] == gen:
            home_win.clearProperty(PLAY_FILL_PROP)


def _wait_for_fill(xbmcgui_mod):
    """Block while a live background fill of the current playlist appends tracks."""
    try:
        home_win = xbmcgui_mod.Window(10000)
    except Exception:
        return
    while True:
        marker = home_win.getProperty(PLAY_FILL_PROP) or ''
        fill_gen, _, beat = marker.partition('|')
        if not fill_gen or fill_gen != (home_win.getProperty(PLAY_GEN_PROP) or ''):
            return
        try:
            if time.time() - float(beat) > FILL_STALE_SECONDS:
                return
        except ValueError:
            return
        time.sleep(0.05)


def queue_tracks(xbmc_mod, xbmcgui_mod, tracks, play_next=False, playback_mode='audio_only'):
    """Append or insert tracks next in the active playlist."""
    norm_list = [t for t in (_fast_track(x) for x in (tracks or [])) if t is not None]
    if not norm_list:
        return 0
    playerid, ptype = get_active_player(xbmc_mod)
    pl_id = PLAYLIST_VIDEO if ptype == 'video' else (
        PLAYLIST_MUSIC if ptype == 'audio' else playlist_id_for_mode(playback_mode)
    )
    insert_pos = -1
    if play_next and playerid is not None:
        state = get_playback_state(xbmc_mod)
        insert_pos = state['queue_index'] + 1
    if insert_pos < 0:
        # An append during a background fill would land between the started list tracks.
        _wait_for_fill(xbmcgui_mod)
    added = 0
    with _PLAY_LOCK:
        playlist = xbmc_mod.PlayList(pl_id)
        for track in norm_list:
            url = track_plugin_url(track)
            li = build_kodi_listitem(xbmcgui_mod, track, url=url, is_playable=True)
            if insert_pos >= 0:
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
