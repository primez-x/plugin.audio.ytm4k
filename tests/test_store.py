# -*- coding: utf-8 -*-
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'resources', 'lib'))

import models
import store


class ModelsAndStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_extract_video_and_playlist_ids(self):
        self.assertEqual(models.extract_video_id('khnokW3Mw24'), 'khnokW3Mw24')
        self.assertEqual(
            models.extract_video_id('https://music.youtube.com/watch?v=khnokW3Mw24&list=RDAMVMkhnokW3Mw24'),
            'khnokW3Mw24',
        )
        self.assertEqual(models.extract_video_id('https://youtu.be/dQw4w9WgXcQ?t=12'), 'dQw4w9WgXcQ')
        self.assertIsNone(models.extract_video_id('https://example.com/not-youtube'))
        self.assertEqual(
            models.extract_playlist_id('https://music.youtube.com/playlist?list=PL1234567890abcdef'),
            'PL1234567890abcdef',
        )

    def test_duration_parser(self):
        self.assertEqual(models.parse_duration_seconds('3:45'), 225)
        self.assertEqual(models.parse_duration_seconds('1:02:03'), 3723)
        self.assertEqual(models.parse_duration_seconds('PT4M12S'), 252)
        self.assertEqual(models.parse_duration_seconds('bad'), 0)

    def test_oauth_file_permissions_0600(self):
        self.store.save_oauth({'client_id': 'cid', 'client_secret': 'sec', 'refresh_token': 'rt'})
        mode = stat.S_IMODE(os.stat(self.store.creds_path).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertTrue(self.store.has_oauth_tokens())
        self.assertEqual(self.store.load_oauth()['client_id'], 'cid')
        self.store.clear_oauth()
        self.assertFalse(self.store.has_oauth_tokens())

    def test_cache_ttl_and_prune(self):
        self.store.cache_set('k1', {'a': 1}, ttl=60, now=1000)
        self.assertEqual(self.store.cache_get('k1', now=1030), {'a': 1})
        self.assertIsNone(self.store.cache_get('k1', now=1061))
        self.store.cache_prune(now=1061)
        self.assertIsNone(self.store.cache_get('k1', now=1000))

    def test_cache_get_stale_and_prune_preserves_library_cache(self):
        self.store.cache_set('lib:liked', {'tracks': [1, 2], 'complete': True}, ttl=60, now=1000)
        val_fresh, is_fresh = self.store.cache_get_stale('lib:liked', now=1030)
        self.assertEqual(val_fresh, {'tracks': [1, 2], 'complete': True})
        self.assertTrue(is_fresh)

        val_stale, is_fresh_2 = self.store.cache_get_stale('lib:liked', now=1500)
        self.assertEqual(val_stale, {'tracks': [1, 2], 'complete': True})
        self.assertFalse(is_fresh_2)

        # Pruning expired transient keys must keep lib:* entries for instant stale-while-revalidate.
        self.store.cache_prune(now=1500)
        val_after, _ = self.store.cache_get_stale('lib:liked', now=1500)
        self.assertEqual(val_after, {'tracks': [1, 2], 'complete': True})

    def test_history_listen_again_favorites_and_local_playlists(self):
        t1 = {'video_id': 'khnokW3Mw24', 'title': 'Instant Crush', 'artist': 'Daft Punk', 'duration': 337}
        t2 = {'video_id': 'dQw4w9WgXcQ', 'title': 'Never Gonna', 'artist': 'Rick Astley', 'duration': 213}
        self.store.record_play(t1, position=10, duration=337, now=100)
        self.store.record_play(t2, position=20, duration=213, now=200)
        self.store.record_play(t1, position=30, duration=337, now=300)
        hist = self.store.get_history()
        self.assertEqual([x['video_id'] for x in hist], ['khnokW3Mw24', 'dQw4w9WgXcQ'])
        again = self.store.get_listen_again()
        self.assertEqual(again[0]['video_id'], 'khnokW3Mw24')
        self.assertEqual(again[0]['play_count'], 2)

        self.store.add_favorite(t2, now=400)
        self.assertTrue(self.store.is_favorite('dQw4w9WgXcQ'))
        self.store.remove_favorite('dQw4w9WgXcQ')
        self.assertFalse(self.store.is_favorite('dQw4w9WgXcQ'))

        pid = self.store.create_local_playlist('Gym Mix', now=500)
        self.store.add_to_local_playlist(pid, t1, now=501)
        self.store.add_to_local_playlist(pid, t2, now=502)
        pls = self.store.list_local_playlists()
        self.assertEqual(len(pls), 1)
        self.assertEqual(pls[0]['track_count'], 2)
        items = self.store.get_local_playlist_items(pid)
        self.assertEqual([x['video_id'] for x in items], ['khnokW3Mw24', 'dQw4w9WgXcQ'])
        self.store.remove_from_local_playlist(pid, 'khnokW3Mw24')
        self.assertEqual(len(self.store.get_local_playlist_items(pid)), 1)
        self.store.delete_local_playlist(pid)
        self.assertEqual(self.store.list_local_playlists(), [])

    def test_video_map_and_lyrics_cache(self):
        self.store.set_music_video_id('khnokW3Mw24', 'a5uQMwRMHcs', now=100)
        self.assertEqual(self.store.get_music_video_id('khnokW3Mw24', ttl=1000, now=500), 'a5uQMwRMHcs')
        self.assertIsNone(self.store.get_music_video_id('khnokW3Mw24', ttl=100, now=500))
        self.store.set_lyrics('daft punk|instant crush', '[00:01.00]Line 1', 'Line 1', now=100)
        lyr = self.store.get_lyrics('daft punk|instant crush', now=200)
        self.assertEqual(lyr['synced'], '[00:01.00]Line 1')


if __name__ == '__main__':
    unittest.main()
