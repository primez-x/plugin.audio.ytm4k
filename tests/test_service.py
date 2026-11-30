# -*- coding: utf-8 -*-
import importlib
import json
import os
import sys
import tempfile
import unittest

from tests.test_plugin import _FakeClient, _FakeOAuth, _install_kodi_stubs


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


class _FakePlaybackPlayer(object):
    def __init__(self, stream_url, total=200.0):
        self.stream_url = stream_url
        self.time = 0.0
        self.total = total
        self.seeks = []
        self.stopped = False

    def isPlaying(self):
        return bool(self.stream_url) and not self.stopped

    def getPlayingFile(self):
        return self.stream_url

    def getTime(self):
        return self.time

    def getTotalTime(self):
        return self.total

    def seekTime(self, target):
        self.seeks.append(target)
        self.time = target

    def stop(self):
        self.stopped = True

    def playnext(self):
        self.seeks.append('PLAYNEXT')


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)

    def tearDown(self):
        self._tmp.cleanup()

    def test_service_subsystems_notification_and_sponsorblock_tick(self):
        settings = {
            'webcast_enabled': True,
            'webcast_lan_access': False,
            'webcast_port': '0',
            'lan_discovery': False,
            'lounge_enabled': False,
            'dial_enabled': False,
            'sponsorblock': True,
            'sponsorblock_music_offtopic': True,
            'prebuffer_next': True,
            'autoplay_radio': False,
        }
        addon, xbmc, xbmcgui, _xp, xbmcvfs = _install_kodi_stubs(self._tmp.name, settings)
        xbmc.executeJSONRPC = lambda raw: json.dumps({'result': []})
        sys.modules.pop('service', None)
        service_mod = importlib.import_module('service')

        # Stub SponsorBlock network call offline
        orig_fetch = service_mod.sponsorblock.fetch_segments
        service_mod.sponsorblock.fetch_segments = lambda vid, categories=None: [
            {'category': 'music_offtopic', 'start': 10.0, 'end': 35.0, 'uuid': 'u1'}
        ]
        try:
            home = xbmcgui.Window(10000)
            svc = service_mod.YTMService(
                addon=addon,
                xbmc_mod=xbmc,
                xbmcgui_mod=xbmcgui,
                xbmcvfs_mod=xbmcvfs,
                oauth=_FakeOAuth(signed_in=False),
                client=_FakeClient(),
                home_win=home,
                sync_workers=True,
            )
            svc.start_subsystems()
            self.assertTrue(home.getProperty('YTM4K.HttpPort').isdigit())

            stream_url = 'http://127.0.0.1:%s/dash/dash-a5uQMwRMHcs.mpd' % home.getProperty('YTM4K.HttpPort')
            home.setProperty('YTM4K.StreamUrl', stream_url)
            home.setProperty('YTM4K.IsVideo', 'true')
            home.setProperty('YTM4K.VideoId', 'a5uQMwRMHcs')
            home.setProperty('YTM4K.CurrentTrackId', 'khnokW3Mw24')
            home.setProperty('YTM4K.CurrentTrackTitle', 'Instant Crush')
            home.setProperty('YTM4K.CurrentTrackArtist', 'Daft Punk')

            player = _FakePlaybackPlayer(stream_url, total=240.0)
            player.time = 10.0
            svc.tick(player, now=1000.0)
            self.assertEqual(player.seeks, [])  # First sample not steady yet
            player.time = 11.0
            svc.tick(player, now=1001.0)
            self.assertEqual(player.seeks, [35.0])  # Skipped music_offtopic segment cleanly

            # Skin OSD ToggleLike notification
            svc.handle_notification('plugin.audio.ytm4k', 'Other.ToggleLike', 'true')
            self.assertEqual(home.getProperty('YTM4K.CurrentTrackLiked'), 'true')
            self.assertTrue(svc.store.is_favorite('khnokW3Mw24'))

            svc.stop_subsystems()
            self.assertEqual(home.getProperty('YTM4K.HttpPort'), '')
        finally:
            service_mod.sponsorblock.fetch_segments = orig_fetch


if __name__ == '__main__':
    unittest.main()
