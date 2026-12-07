# -*- coding: utf-8 -*-
import importlib
import json
import os
import sys
import tempfile
import types
import unittest


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def _install_kodi_stubs(profile_dir, settings=None):
    settings = dict(settings or {})

    class FakeAddon(object):
        def getAddonInfo(self, key):
            return {
                'id': 'plugin.audio.ytm4k',
                'name': 'YTM4K (YouTube Music)',
                'path': ROOT,
                'profile': profile_dir,
                'icon': os.path.join(ROOT, 'resources', 'media', 'icon.png'),
            }.get(key, '')

        def getSetting(self, key):
            return str(settings.get(key, ''))

        def getSettingBool(self, key):
            val = settings.get(key, True)
            if isinstance(val, bool):
                return val
            return str(val).lower() in ('true', '1', 'yes')

        def setSetting(self, key, val):
            settings[key] = str(val)

        def getLocalizedString(self, sid):
            return 'STR_%d' % int(sid)

    class FakeTag(object):
        def __init__(self):
            self.fields = {}

        def setTitle(self, v):
            self.fields['title'] = v

        def setArtist(self, v):
            self.fields['artist'] = v

        def setAlbum(self, v):
            self.fields['album'] = v

        def setDuration(self, v):
            self.fields['duration'] = v

        def setYear(self, v):
            self.fields['year'] = v

        def setTrack(self, v):
            self.fields['track'] = v

    class FakeListItem(object):
        def __init__(self, label='', label2='', path=''):
            self.label = label
            self.label2 = label2
            self.path = path
            self.art = {}
            self.props = {}
            self.cm = []
            self.mime = ''
            self.tag = FakeTag()

        def setArt(self, art):
            self.art.update(art)

        def setProperty(self, k, v):
            self.props[k] = v

        def setMimeType(self, m):
            self.mime = m

        def setContentLookup(self, _v):
            pass

        def addContextMenuItems(self, items):
            self.cm.extend(items)

        def getMusicInfoTag(self):
            return self.tag

    class FakeWindow(object):
        def __init__(self, _wid=10000):
            self.props = {}

        def setProperty(self, k, v):
            self.props[k] = str(v)

        def getProperty(self, k):
            return self.props.get(k, '')

        def clearProperty(self, k):
            self.props.pop(k, None)

    class FakeDialog(object):
        notifications = []
        texts = []

        def notification(self, *args):
            self.notifications.append(args)

        def ok(self, *args):
            pass

        def textviewer(self, title, body):
            self.texts.append((title, body))

    class FakePlayList(object):
        def __init__(self, pid):
            self.pid = pid
            self.items = []

        def clear(self):
            self.items.clear()

        def add(self, url, li, index=-1):
            if index >= 0:
                self.items.insert(index, (url, li))
            else:
                self.items.append((url, li))

    class FakePlayer(object):
        played = []

        def play(self, item, startpos=0):
            self.played.append((item, startpos))

    xbmc = types.ModuleType('xbmc')
    xbmc.LOGINFO = 1
    xbmc.LOGWARNING = 2
    xbmc.LOGERROR = 3
    xbmc.log = lambda msg, level=1: None
    xbmc.sleep = lambda ms: None
    xbmc.executebuiltin = lambda cmd: None
    xbmc.getInfoLabel = lambda lbl: '21.3' if lbl == 'System.BuildVersion' else ''
    xbmc.executeJSONRPC = lambda raw: json.dumps({'result': []})
    xbmc.PlayList = FakePlayList
    xbmc.Player = FakePlayer
    xbmc.Monitor = object

    xbmcaddon = types.ModuleType('xbmcaddon')
    xbmcaddon.Addon = FakeAddon

    xbmcgui = types.ModuleType('xbmcgui')
    xbmcgui.ListItem = FakeListItem
    xbmcgui.Window = FakeWindow
    xbmcgui.WindowDialog = object
    xbmcgui.Dialog = FakeDialog

    xbmcplugin = types.ModuleType('xbmcplugin')
    xbmcplugin.entries = []
    xbmcplugin.resolved = []
    xbmcplugin.contents = []
    xbmcplugin.end_calls = []
    xbmcplugin.setContent = lambda h, c: xbmcplugin.contents.append(c)
    xbmcplugin.addDirectoryItem = lambda h, u, li, isFolder=False, totalItems=0: xbmcplugin.entries.append((u, li, isFolder))
    xbmcplugin.endOfDirectory = lambda h, succeeded=True, updateListing=False, cacheToDisc=True: xbmcplugin.end_calls.append(
        {'succeeded': succeeded, 'updateListing': updateListing, 'cacheToDisc': cacheToDisc}
    )
    xbmcplugin.setResolvedUrl = lambda h, ok, li: xbmcplugin.resolved.append((ok, li))

    xbmcvfs = types.ModuleType('xbmcvfs')
    xbmcvfs.translatePath = lambda p: p

    for name, mod in (
        ('xbmc', xbmc),
        ('xbmcaddon', xbmcaddon),
        ('xbmcgui', xbmcgui),
        ('xbmcplugin', xbmcplugin),
        ('xbmcvfs', xbmcvfs),
    ):
        sys.modules[name] = mod

    return FakeAddon(), xbmc, xbmcgui, xbmcplugin, xbmcvfs


class _FakeOAuth(object):
    def __init__(self, signed_in=False):
        self._signed_in = signed_in

    def is_configured(self):
        return True

    def is_signed_in(self):
        return self._signed_in

    def sign_out(self):
        self._signed_in = False


class _FakeClient(object):
    def get_radio(self, vid, limit=30):
        return [{'video_id': 'dQw4w9WgXcQ', 'title': 'Radio Pick', 'artist': 'Rick', 'duration': 213}]

    def get_charts(self, country='US', videos=True):
        return {'songs': [{'video_id': 'khnokW3Mw24', 'title': 'Instant Crush', 'artist': 'Daft Punk', 'duration': 337}]}

    def get_liked_songs(self, limit=200):
        return [{'video_id': 'khnokW3Mw24', 'title': 'Instant Crush', 'artist': 'Daft Punk', 'duration': 337}]

    def search(self, query, filter_type=None, limit=40):
        if filter_type == 'artists':
            return {'tracks': [], 'videos': [], 'albums': [], 'artists': [{'id': 'UC123', 'title': 'Daft Punk'}], 'playlists': []}
        if filter_type == 'albums':
            return {'tracks': [], 'videos': [], 'albums': [{'id': 'MPREb_1', 'title': 'Discovery'}], 'artists': [], 'playlists': []}
        if filter_type == 'playlists':
            return {'tracks': [], 'videos': [], 'albums': [], 'artists': [], 'playlists': [{'id': 'PL123', 'title': 'Daft Mix'}]}
        if filter_type == 'videos':
            return {'tracks': [], 'videos': [{'video_id': 'a5uQMwRMHcs', 'title': 'Instant Crush MV', 'artist': 'Daft Punk', 'duration': 339}], 'albums': [], 'artists': [], 'playlists': []}
        return {
            'tracks': [{'video_id': 'khnokW3Mw24', 'title': 'Instant Crush', 'artist': 'Daft Punk', 'duration': 337}],
            'videos': [],
            'albums': [{'id': 'MPREb_1', 'title': 'Discovery'}],
            'artists': [{'id': 'UC123', 'title': 'Daft Punk'}],
            'playlists': [{'id': 'PL123', 'title': 'Daft Mix'}],
        }

    def find_official_music_video(self, title, artist, audio_video_id=''):
        if title == 'Instant Crush':
            return 'a5uQMwRMHcs'
        return None

    def resolve_audio_stream(self, video_id, preferred_codec='opus'):
        return {
            'url': 'https://rr1.googlevideo.com/audio/%s' % video_id,
            'mime': 'audio/webm',
            'itag': 251,
            'bitrate': 165000,
            'duration': 337,
            'headers': {'User-Agent': 'TestUA'},
            'client': 'android_testsuite',
        }

    def resolve_video_playback(self, video_id):
        return {
            'adaptive_formats': [
                {
                    'itag': 315,
                    'url': 'https://rr1.googlevideo.com/v/%s' % video_id,
                    'mimeType': 'video/webm; codecs="vp9"',
                    'width': 3840,
                    'height': 2160,
                    'fps': 60,
                    'bitrate': 20000000,
                    'approxDurationMs': '337000',
                    'initRange': {'start': '0', 'end': '200'},
                    'indexRange': {'start': '201', 'end': '900'},
                },
                {
                    'itag': 140,
                    'url': 'https://rr1.googlevideo.com/a/%s' % video_id,
                    'mimeType': 'audio/mp4; codecs="mp4a.40.2"',
                    'bitrate': 131000,
                    'audioChannels': 2,
                    'audioSampleRate': '44100',
                    'approxDurationMs': '337000',
                    'initRange': {'start': '0', 'end': '200'},
                    'indexRange': {'start': '201', 'end': '900'},
                },
            ],
            'hls_url': '',
            'progressive_url': '',
            'duration': 337,
            'headers': {'User-Agent': 'TestUA'},
            'client': 'android_testsuite',
        }


class PluginTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_plugin(self, settings=None, signed_in=False):
        addon, xbmc, xbmcgui, xbmcplugin, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        sys.modules.pop('plugin', None)
        plugin_mod = importlib.import_module('plugin')
        home = xbmcgui.Window(10000)
        plug = plugin_mod.YTMPlugin(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=xbmcvfs,
            oauth=_FakeOAuth(signed_in=signed_in),
            client=_FakeClient(),
            home_win=home,
        )
        return plug, xbmcplugin, home

    def test_root_menu_adapts_to_auth_state(self):
        plug_out, xp_out, _ = self._make_plugin(signed_in=False)
        plug_out.dispatch('plugin://plugin.audio.ytm4k/', 1)
        urls_out = [u for u, _li, _f in xp_out.entries]
        self.assertNotIn('plugin://plugin.audio.ytm4k/liked', urls_out)
        self.assertIn('plugin://plugin.audio.ytm4k/auth/start', urls_out)

        plug_in, xp_in, _ = self._make_plugin(signed_in=True)
        plug_in.dispatch('plugin://plugin.audio.ytm4k/', 1)
        urls_in = [u for u, _li, _f in xp_in.entries]
        self.assertIn('plugin://plugin.audio.ytm4k/liked', urls_in)
        self.assertIn('plugin://plugin.audio.ytm4k/albums', urls_in)
        self.assertNotIn('plugin://plugin.audio.ytm4k/auth/start', urls_in)

    def test_play_audio_uses_local_proxy_and_records_history(self):
        plug, xp, home = self._make_plugin(settings={'playback_mode': 'audio_only'})
        home.setProperty('YTM4K.HttpPort', '8765')
        plug.dispatch('plugin://plugin.audio.ytm4k/play', 1, '?video_id=khnokW3Mw24&title=Instant+Crush&artist=Daft+Punk')
        self.assertEqual(len(xp.resolved), 1)
        ok, li = xp.resolved[0]
        self.assertTrue(ok)
        self.assertEqual(li.path, 'http://127.0.0.1:8765/audio/khnokW3Mw24')
        self.assertEqual(home.getProperty('YTM4K.IsVideo'), '')
        self.assertEqual(plug.store.get_history()[0]['video_id'], 'khnokW3Mw24')

    def test_play_music_video_builds_dash_mpd_and_falls_back_when_missing(self):
        plug, xp, home = self._make_plugin(settings={'playback_mode': 'video_when_available'})
        home.setProperty('YTM4K.HttpPort', '8765')
        plug.dispatch('plugin://plugin.audio.ytm4k/play', 1, '?video_id=khnokW3Mw24&title=Instant+Crush&artist=Daft+Punk')
        ok, li = xp.resolved[-1]
        self.assertTrue(ok)
        self.assertEqual(li.path, 'http://127.0.0.1:8765/dash/dash-a5uQMwRMHcs.mpd')
        self.assertEqual(li.props.get('inputstream'), 'inputstream.adaptive')
        self.assertEqual(home.getProperty('YTM4K.IsVideo'), 'true')
        self.assertEqual(home.getProperty('YTM4K.VideoId'), 'a5uQMwRMHcs')

        # Track without official music video falls back to PAPlayer audio proxy
        plug.dispatch('plugin://plugin.audio.ytm4k/play', 1, '?video_id=dQw4w9WgXcQ&title=No+MV+Track&artist=Nobody')
        ok2, li2 = xp.resolved[-1]
        self.assertTrue(ok2)
        self.assertEqual(li2.path, 'http://127.0.0.1:8765/audio/dQw4w9WgXcQ')
        self.assertEqual(home.getProperty('YTM4K.IsVideo'), '')

    def test_filtered_search_omits_redundant_prefixes_and_handles_empty_query(self):
        plug, xp, _ = self._make_plugin()
        plug.dispatch('plugin://plugin.audio.ytm4k/search/', 1, '?filter=artists&q=')
        self.assertEqual(xp.entries, [])

        plug.dispatch('plugin://plugin.audio.ytm4k/search/', 1, '?filter=artists&q=daft%20punk')
        self.assertEqual([li.label for _u, li, _f in xp.entries], ['Daft Punk'])
        self.assertEqual(xp.contents[-1], 'artists')

        xp.entries.clear()
        xp.contents.clear()
        plug.dispatch('plugin://plugin.audio.ytm4k/search/', 1, '?filter=albums&q=daft%20punk')
        self.assertEqual([li.label for _u, li, _f in xp.entries], ['Discovery'])
        self.assertEqual(xp.contents[-1], 'albums')

        xp.entries.clear()
        xp.contents.clear()
        plug.dispatch('plugin://plugin.audio.ytm4k/search/', 1, '?filter=playlists&q=daft%20punk')
        self.assertEqual([li.label for _u, li, _f in xp.entries], ['Daft Mix'])
        self.assertEqual(xp.contents[-1], 'files')

        xp.entries.clear()
        xp.contents.clear()
        plug.dispatch('plugin://plugin.audio.ytm4k/search/', 1, '?filter=videos&q=daft%20punk')
        self.assertEqual([li.label for _u, li, _f in xp.entries], ['Instant Crush MV'])
        self.assertEqual(xp.contents[-1], 'musicvideos')

        # Unfiltered search keeps type prefixes so mixed results stay distinct.
        xp.entries.clear()
        plug.dispatch('plugin://plugin.audio.ytm4k/search/', 1, '?q=daft%20punk')
        labels = [li.label for _u, li, _f in xp.entries]
        self.assertIn('[Album] Discovery', labels)
        self.assertIn('[Artist] Daft Punk', labels)
        self.assertIn('[Playlist] Daft Mix', labels)

    def test_liked_uses_local_favorites_when_signed_out_and_merges_when_signed_in(self):
        plug_out, xp_out, _ = self._make_plugin(signed_in=False)
        plug_out.store.add_favorite({'video_id': 'dQw4w9WgXcQ', 'title': 'Local Fav', 'artist': 'Rick'})
        plug_out.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        self.assertEqual([li.label for _u, li, _f in xp_out.entries], ['Local Fav'])

        plug_in, xp_in, _ = self._make_plugin(signed_in=True)
        plug_in.store.add_favorite({'video_id': 'khnokW3Mw24', 'title': 'Instant Crush', 'artist': 'Daft Punk'})
        plug_in.store.add_favorite({'video_id': 'dQw4w9WgXcQ', 'title': 'Local Fav', 'artist': 'Rick'})
        plug_in.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        self.assertEqual([li.label for _u, li, _f in xp_in.entries], ['Instant Crush', 'Local Fav'])

    def test_audio_only_emits_direct_playable_items_while_video_mode_uses_play_queue(self):
        plug_audio, xp_audio, _ = self._make_plugin(settings={'playback_mode': 'audio_only'}, signed_in=True)
        plug_audio.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        self.assertEqual(len(xp_audio.entries), 1)
        url_a, li_a, is_folder_a = xp_audio.entries[0]
        self.assertFalse(is_folder_a)
        self.assertTrue(url_a.startswith('plugin://plugin.audio.ytm4k/play?'))
        self.assertEqual(li_a.props.get('IsPlayable'), 'true')

        plug_vid, xp_vid, _ = self._make_plugin(settings={'playback_mode': 'video_when_available'}, signed_in=True)
        plug_vid.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        url_v, li_v, is_folder_v = xp_vid.entries[0]
        self.assertFalse(is_folder_v)
        self.assertTrue(url_v.startswith('plugin://plugin.audio.ytm4k/play_queue?'))
        self.assertNotEqual(li_v.props.get('IsPlayable'), 'true')

    def test_play_tracks_fast_aborts_superseded_loop_and_unshuffles(self):
        import kodi_bridge
        addon, xbmc, xbmcgui, _xp, _vfs = _install_kodi_stubs(self._tmp.name)
        home = xbmcgui.Window(10000)
        unshuffled = []
        added_urls = []
        played = []

        class _CheckingPlayList(object):
            def __init__(self, pid):
                self.pid = pid

            def clear(self):
                added_urls.clear()

            def unshuffle(self):
                unshuffled.append(self.pid)

            def add(self, url, li, index=-1):
                added_urls.append(url)
                if len(added_urls) == 2:
                    # Simulate a newer click superseding this build loop.
                    home.setProperty('YTM4K.PlayGen', 'newer-token')

        class _RecPlayer(object):
            def play(self, item, startpos=0):
                played.append(startpos)

        xbmc.PlayList = _CheckingPlayList
        xbmc.Player = _RecPlayer
        xbmcgui.Window = lambda _wid=10000: home

        tracks = [
            {'video_id': 'vid0000000%d' % i, 'title': 'Song %d' % i, 'artist': 'Artist'}
            for i in range(5)
        ]
        ok = kodi_bridge.play_tracks_fast(xbmc, xbmcgui, tracks, start_index=1, playback_mode='audio_only')
        self.assertFalse(ok)
        self.assertEqual(unshuffled, [0])
        self.assertEqual(len(added_urls), 2)
        self.assertEqual(played, [])

    def test_liked_serves_full_cached_library_above_200_with_zero_network_and_batch_items(self):
        plug, xp, _home = self._make_plugin(settings={'playback_mode': 'audio_only'}, signed_in=True)
        batch_calls = []
        xp.addDirectoryItems = lambda h, items, totalItems=0: (
            batch_calls.append(len(items)),
            xp.entries.extend(items),
            True,
        )[-1]
        cached_tracks = [
            {'type': 'track', 'video_id': 'vid%08d' % i, 'title': 'Track %d' % i, 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''}
            for i in range(550)
        ]
        plug.store.cache_set('lib:liked', {'tracks': cached_tracks, 'complete': True}, ttl=900)
        plug.client.get_liked_songs = lambda limit=200: (_ for _ in ()).throw(AssertionError('network call should not run on warm cache'))

        plug.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        self.assertEqual(len(xp.entries), 550)
        self.assertEqual(batch_calls, [550])

    def test_liked_stale_cache_returns_immediately_and_triggers_background_sync(self):
        plug, xp, _home = self._make_plugin(settings={'playback_mode': 'audio_only'}, signed_in=True)
        notified = []
        plug.xbmc.executeJSONRPC = lambda raw: notified.append(json.loads(raw)) or json.dumps({'result': 'OK'})
        stale_tracks = [
            {'type': 'track', 'video_id': 'stl%08d' % i, 'title': 'Stale %d' % i, 'artist': 'Artist', 'album': '', 'duration': 180, 'thumbnail': ''}
            for i in range(25)
        ]
        plug.store.cache_set('lib:liked', {'tracks': stale_tracks, 'complete': True}, ttl=60, now=1.0)
        plug.client.get_liked_songs = lambda limit=200: (_ for _ in ()).throw(AssertionError('stale cache must not block on network'))

        plug.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        self.assertEqual(len(xp.entries), 25)
        self.assertTrue(any(
            req['method'] == 'JSONRPC.NotifyAll' and req['params']['message'] == 'SyncLibrary' for req in notified
        ))

    def test_liked_cold_cache_fetches_fast_first_page_and_triggers_full_background_sync(self):
        plug, xp, _home = self._make_plugin(settings={'playback_mode': 'audio_only'}, signed_in=True)
        notified = []
        requested_limits = []
        plug.xbmc.executeJSONRPC = lambda raw: notified.append(json.loads(raw)) or json.dumps({'result': 'OK'})

        def fake_liked(limit=200):
            requested_limits.append(limit)
            return [
                {'video_id': 'cld%08d' % i, 'title': 'Cold %d' % i, 'artist': 'Artist', 'duration': 180}
                for i in range(min(limit, 200))
            ]

        plug.client.get_liked_songs = fake_liked
        plug.dispatch('plugin://plugin.audio.ytm4k/liked/', 1)
        self.assertEqual(requested_limits, [200])
        self.assertEqual(len(xp.entries), 200)
        self.assertTrue(any(
            req['method'] == 'JSONRPC.NotifyAll' and req['params']['message'] == 'SyncLibrary' for req in notified
        ))

    def test_dynamic_directories_disable_kodi_disk_archive_cache(self):
        plug, xp, _home = self._make_plugin(settings={'playback_mode': 'audio_only'}, signed_in=True)
        plug.store.cache_set('lib:liked', {'tracks': [
            {'type': 'track', 'video_id': 'khnokW3Mw24', 'title': 'Instant Crush', 'artist': 'Daft Punk', 'album': '', 'duration': 337, 'thumbnail': ''}
        ], 'complete': True}, ttl=900)
        for route in ('plugin://plugin.audio.ytm4k/', 'plugin://plugin.audio.ytm4k/liked/', 'plugin://plugin.audio.ytm4k/home'):
            xp.end_calls.clear()
            plug.dispatch(route, 1)
            self.assertEqual(len(xp.end_calls), 1)
            self.assertFalse(xp.end_calls[0]['cacheToDisc'], 'route %s must pass cacheToDisc=False' % route)


if __name__ == '__main__':
    unittest.main()
