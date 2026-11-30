import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))

import lyrics  # noqa: E402
from store import Store  # noqa: E402


_NETWORK_GUARD = mock.patch('urllib.request.urlopen',
                            side_effect=AssertionError('network access in tests'))


def setUpModule():
    _NETWORK_GUARD.start()


def tearDownModule():
    _NETWORK_GUARD.stop()


SYNCED = '[00:01.00]Hello\n[00:02.50]World'


def not_found(url):
    return urllib.error.HTTPError(url, 404, 'Not Found', {}, None)


class FakeLrclib(object):
    """route(path, params) -> JSON value or exception."""

    def __init__(self, route):
        self.route = route
        self.calls = []

    def __call__(self, url, headers, timeout):
        parts = urllib.parse.urlsplit(url)
        params = dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append({'path': parts.path, 'params': params, 'headers': headers})
        reply = self.route(parts.path, params)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply).encode('utf-8')


class FetchLyricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_match_then_cache(self):
        opener = FakeLrclib(lambda path, params: {
            'trackName': 'Song', 'syncedLyrics': SYNCED, 'plainLyrics': 'Hello\nWorld'})
        result = lyrics.fetch_lyrics('Song', 'Artist', 'Album', 200, store=self.store, opener=opener)
        self.assertEqual(result, {'synced': SYNCED, 'plain': 'Hello\nWorld', 'source': 'lrclib'})
        call = opener.calls[0]
        self.assertEqual(call['path'], '/api/get')
        self.assertEqual(call['params'], {'track_name': 'Song', 'artist_name': 'Artist',
                                          'album_name': 'Album', 'duration': '200'})
        self.assertEqual(call['headers']['User-Agent'], 'YTM4K-Kodi/0.1.0')
        cached = lyrics.fetch_lyrics('Song', 'Artist', 'Album', 200, store=self.store, opener=opener)
        self.assertEqual(cached['source'], 'cache')
        self.assertEqual(cached['synced'], SYNCED)
        self.assertEqual(len(opener.calls), 1)

    def test_search_fallback_prefers_synced_close_duration(self):
        results = [
            {'trackName': 'Song', 'duration': 260, 'syncedLyrics': '[00:01.00]far'},
            {'trackName': 'Other Tune', 'duration': 200, 'syncedLyrics': '[00:01.00]other'},
            {'trackName': 'Song', 'duration': 201, 'plainLyrics': 'plain only'},
            {'trackName': 'Song (Live)', 'duration': 203, 'syncedLyrics': '[00:01.00]good'},
            {'trackName': 'Song', 'duration': 200, 'instrumental': True},
        ]

        def route(path, params):
            return not_found(path) if path == '/api/get' else results

        opener = FakeLrclib(route)
        result = lyrics.fetch_lyrics('Song', 'Artist', duration=200, opener=opener)
        self.assertEqual(result, {'synced': '[00:01.00]good', 'plain': '', 'source': 'lrclib'})
        self.assertEqual(opener.calls[0]['params'], {'track_name': 'Song', 'artist_name': 'Artist',
                                                     'duration': '200'})
        self.assertEqual(opener.calls[1]['path'], '/api/search')

    def test_search_retries_with_clean_title_and_primary_artist(self):
        def route(path, params):
            if path == '/api/get':
                return not_found(path)
            if params == {'track_name': 'Song', 'artist_name': 'Artist'}:
                return [{'trackName': 'Song', 'duration': 180, 'plainLyrics': 'words'}]
            return []

        opener = FakeLrclib(route)
        result = lyrics.fetch_lyrics('Song (Official Video) feat. Guest', 'Artist & Guest',
                                     duration=181, opener=opener)
        self.assertEqual(result, {'synced': '', 'plain': 'words', 'source': 'lrclib'})
        self.assertEqual([call['path'] for call in opener.calls],
                         ['/api/get', '/api/search', '/api/search'])

    def test_instrumental_is_cached_as_miss_for_one_day(self):
        opener = FakeLrclib(lambda path, params: {'trackName': 'Song', 'instrumental': True})
        result = lyrics.fetch_lyrics('Song', 'Artist', duration=100, store=self.store, opener=opener)
        self.assertEqual(result, {'synced': '', 'plain': '', 'source': 'none'})
        self.assertEqual(len(opener.calls), 1)
        lyrics.fetch_lyrics('Song', 'Artist', duration=100, store=self.store, opener=opener)
        self.assertEqual(len(opener.calls), 1)
        key = lyrics.cache_key('Song', 'Artist', 100)
        self.store.set_lyrics(key, '', '', now=time.time() - 2 * lyrics.MISS_TTL)
        lyrics.fetch_lyrics('Song', 'Artist', duration=100, store=self.store, opener=opener)
        self.assertEqual(len(opener.calls), 2)

    def test_network_failure_is_not_cached(self):
        opener = FakeLrclib(lambda path, params: urllib.error.URLError('offline'))
        result = lyrics.fetch_lyrics('Song', 'Artist', store=self.store, opener=opener)
        self.assertEqual(result['source'], 'none')
        self.assertIsNone(self.store.get_lyrics(lyrics.cache_key('Song', 'Artist')))

    def test_server_error_and_bad_json_return_none(self):
        error = urllib.error.HTTPError('u', 500, 'err', {}, None)
        self.assertEqual(lyrics.fetch_lyrics('Song', 'A', opener=FakeLrclib(
            lambda path, params: error))['source'], 'none')
        self.assertEqual(lyrics.fetch_lyrics('Song', 'A', opener=lambda url, headers, timeout: b'<html>'),
                         {'synced': '', 'plain': '', 'source': 'none'})

    def test_empty_title_makes_no_request(self):
        opener = FakeLrclib(lambda path, params: {})
        self.assertEqual(lyrics.fetch_lyrics('  ', 'Artist', opener=opener)['source'], 'none')
        self.assertEqual(opener.calls, [])

    def test_cache_key_normalizes_case_and_accents(self):
        self.assertEqual(lyrics.cache_key('Café  Song', 'ARTIST', 200.4),
                         lyrics.cache_key('cafe song', 'artist', 200))


class ParseLrcTests(unittest.TestCase):
    def test_parses_sorted_lines_with_repeats_and_metadata(self):
        text = ('[ar:Artist]\n[ti:Song]\n'
                '[00:20.00][00:05.50]Chorus\n'
                '[00:01.00]First <00:01.20>word\n'
                '[01:02:50]Colon fraction\n'
                '[00:10.123]\n'
                'no timestamp\n')
        self.assertEqual(lyrics.parse_lrc(text), [
            (1.0, 'First word'),
            (5.5, 'Chorus'),
            (10.123, ''),
            (20.0, 'Chorus'),
            (62.5, 'Colon fraction'),
        ])

    def test_offset_shifts_lines_earlier(self):
        self.assertEqual(lyrics.parse_lrc('[offset:+500]\n[00:01.00]A\n[00:00.20]B'),
                         [(0.0, 'B'), (0.5, 'A')])

    def test_non_text_returns_empty(self):
        self.assertEqual(lyrics.parse_lrc(None), [])
        self.assertEqual(lyrics.parse_lrc(''), [])


if __name__ == '__main__':
    unittest.main()
