import base64
import json
import sys
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))

import innertube  # noqa: E402
import models  # noqa: E402
from innertube import InnertubeError, YTMClient  # noqa: E402
from oauth import OAuthError  # noqa: E402


_NETWORK_GUARD = mock.patch('urllib.request.urlopen',
                            side_effect=AssertionError('network access in tests'))


def setUpModule():
    _NETWORK_GUARD.start()


def tearDownModule():
    _NETWORK_GUARD.stop()


# --- WEB_REMIX response builders (shapes as parsed by ytmusicapi) ---

SEP = {'text': ' \u2022 '}
ART = 'https://lh3.googleusercontent.com/art=w120-h120-l90-rj'
ART_HI = 'https://lh3.googleusercontent.com/art=w1200-h1200-l90-rj'


def vid(name):
    return (name + '___________')[:11]


def browse_nav(browse_id, page_type=None, params=None):
    endpoint = {'browseId': browse_id}
    if page_type:
        endpoint['browseEndpointContextSupportedConfigs'] = {
            'browseEndpointContextMusicConfig': {'pageType': 'MUSIC_PAGE_TYPE_' + page_type}}
    if params:
        endpoint['params'] = params
    return {'browseEndpoint': endpoint}


def watch_nav(video_id, video_type='ATV'):
    return {'watchEndpoint': {'videoId': video_id, 'watchEndpointMusicSupportedConfigs': {
        'watchEndpointMusicConfig': {'musicVideoType': 'MUSIC_VIDEO_TYPE_' + video_type}}}}


def run(text, nav=None):
    entry = {'text': text}
    if nav:
        entry['navigationEndpoint'] = nav
    return entry


def artist_run(name, channel_id):
    return run(name, browse_nav(channel_id, 'ARTIST'))


def album_run(name, browse_id):
    return run(name, browse_nav(browse_id, 'ALBUM'))


def joined(*segments):
    runs = []
    for segment in segments:
        if runs:
            runs.append(SEP)
        runs.extend(segment if isinstance(segment, list) else [run(segment)])
    return runs


def thumbs(url=ART, size=120):
    return {'musicThumbnailRenderer': {'thumbnail': {'thumbnails': [
        {'url': url, 'width': size, 'height': size}]}}}


def song_item(video_id, title, subtitle_runs, video_type='ATV', duration=None, index=None,
              columns=None, nav=None):
    flex = [{'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': [
        run(title, watch_nav(video_id, video_type) if video_id else None)]}}}]
    for column in columns or [subtitle_runs]:
        flex.append({'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': column}}})
    item = {'flexColumns': flex, 'thumbnail': thumbs()}
    if video_id:
        item['playlistItemData'] = {'videoId': video_id}
    if duration:
        item['fixedColumns'] = [{'musicResponsiveListItemFixedColumnRenderer': {
            'text': {'runs': [run(duration)]}}}]
    if index is not None:
        item['index'] = {'runs': [run(str(index))]}
    if nav:
        item['navigationEndpoint'] = nav
    return {'musicResponsiveListItemRenderer': item}


def collection_item(browse_id, page_type, title, subtitle_runs):
    return {'musicResponsiveListItemRenderer': {
        'flexColumns': [
            {'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': [run(title)]}}},
            {'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': subtitle_runs}}}],
        'thumbnail': thumbs(),
        'navigationEndpoint': browse_nav(browse_id, page_type)}}


def two_row(browse_id, page_type, title, subtitle_runs, video_id=None, video_type='OMV'):
    nav = watch_nav(video_id, video_type) if video_id else browse_nav(browse_id, page_type)
    return {'musicTwoRowItemRenderer': {
        'title': {'runs': [run(title, nav)]},
        'subtitle': {'runs': subtitle_runs},
        'navigationEndpoint': nav,
        'thumbnailRenderer': thumbs()}}


def shelf(items, continuation=None, key='musicShelfRenderer', title=None):
    body = {'contents': list(items)}
    if continuation:
        body['continuations'] = [{'nextContinuationData': {'continuation': continuation}}]
    if title:
        body['title'] = {'runs': [title]}
    return {key: body}


def carousel(title, items, more=None):
    header = {'title': {'runs': [run(title, more)]}}
    return {'musicCarouselShelfRenderer': {
        'header': {'musicCarouselShelfBasicHeaderRenderer': header}, 'contents': list(items)}}


def section_list(*sections):
    return {'contents': {'singleColumnBrowseResultsRenderer': {'tabs': [{'tabRenderer': {
        'content': {'sectionListRenderer': {'contents': list(sections)}}}}]}}}


def two_column(header, *sections):
    return {'contents': {'twoColumnBrowseResultsRenderer': {
        'tabs': [{'tabRenderer': {'content': {'sectionListRenderer': {'contents': [header]}}}}],
        'secondaryContents': {'sectionListRenderer': {
            'contents': list(sections),
            'continuations': [{'nextContinuationData': {'continuation': 'SUGGESTIONS'}}]}}}}}


def search_page(*sections):
    return {'contents': {'tabbedSearchResultsRenderer': {'tabs': [{'tabRenderer': {
        'content': {'sectionListRenderer': {'contents': list(sections)}}}}]}}}


def panel_item(video_id, title, byline_runs, duration='3:30', video_type='ATV'):
    return {'videoId': video_id, 'title': {'runs': [run(title)]},
            'longBylineText': {'runs': byline_runs}, 'lengthText': {'runs': [run(duration)]},
            'thumbnail': {'thumbnails': [{'url': ART, 'width': 60, 'height': 60}]},
            'navigationEndpoint': watch_nav(video_id, video_type)}


class FakeOpener(object):
    """POST transport: routes are (predicate(call), reply) pairs; reply may be callable."""

    def __init__(self, *routes):
        self.routes = list(routes)
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, url, data, headers, timeout):
        parts = urllib.parse.urlsplit(url)
        call = {'url': url, 'path': parts.path, 'query': dict(urllib.parse.parse_qsl(parts.query)),
                'body': json.loads(data.decode('utf-8')), 'headers': headers, 'timeout': timeout}
        with self.lock:
            self.calls.append(call)
        for predicate, reply in self.routes:
            if predicate(call):
                if callable(reply):
                    reply = reply(call)
                if isinstance(reply, Exception):
                    raise reply
                if isinstance(reply, bytes):
                    return reply
                return json.dumps(reply).encode('utf-8')
        raise AssertionError('Unexpected request %s %s' % (url, call['body']))


def on(endpoint, **fields):
    def predicate(call):
        if not call['path'].endswith('/youtubei/v1/' + endpoint):
            return False
        return all(call['body'].get(key) == value for key, value in fields.items())
    return predicate


def on_ctoken(endpoint, token):
    return lambda call: call['path'].endswith('/' + endpoint) and call['query'].get('ctoken') == token


class FakeOAuth(object):
    def __init__(self, signed_in=True, token='tv-token', liked=None, liked_error=None, playlist=None):
        self.signed_in = signed_in
        self.token = token
        self.liked = liked or []
        self.liked_error = liked_error
        self.playlist = playlist
        self.requests = []

    def is_signed_in(self):
        return self.signed_in

    def get_access_token(self):
        return self.token if self.signed_in else None

    def get_liked_songs(self, limit=100):
        self.requests.append(('liked', limit))
        if self.liked_error:
            raise self.liked_error
        return self.liked[:limit]

    def get_playlist_items_data_api(self, playlist_id, limit=200):
        self.requests.append(('playlist', playlist_id, limit))
        if self.playlist is None:
            raise OAuthError('Not found', 404)
        return self.playlist[:limit]


# --- Tests ---

class RequestShapeTests(unittest.TestCase):
    def test_web_remix_is_signed_out_even_with_oauth(self):
        opener = FakeOpener((on('search'), search_page()))
        YTMClient('de', 'DE', oauth=FakeOAuth(), opener=opener).search('query')
        call = opener.calls[0]
        self.assertEqual(call['url'], 'https://music.youtube.com/youtubei/v1/search'
                         '?key=AIzaSyC9XL3ZjWddXya6X74dJoCTL-WEYFDNX30&prettyPrint=false')
        self.assertEqual(call['body']['context']['client'], {
            'clientName': 'WEB_REMIX', 'clientVersion': '1.20260401.01.00', 'hl': 'de', 'gl': 'DE'})
        self.assertNotIn('Authorization', call['headers'])
        self.assertEqual(call['body']['query'], 'query')
        self.assertNotIn('params', call['body'])

    def test_tvhtml5_uses_bearer_without_key(self):
        opener = FakeOpener((on('browse'), {}))
        YTMClient(oauth=FakeOAuth(), opener=opener).get_library_playlists()
        call = opener.calls[0]
        self.assertEqual(call['url'], 'https://www.youtube.com/youtubei/v1/browse?alt=json')
        self.assertEqual(call['headers']['Authorization'], 'Bearer tv-token')
        self.assertTrue(call['headers']['X-Goog-Request-Time'].isdigit())
        self.assertEqual(call['headers']['User-Agent'], 'Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version')
        self.assertEqual(call['body']['context']['client']['clientName'], 'TVHTML5')
        self.assertEqual(call['body']['context']['client']['clientVersion'], '7.20250923.13.00')
        self.assertEqual(call['body']['browseId'], 'FEmusic_liked_playlists')

    def test_player_clients_follow_smarttube_payloads(self):
        opener = FakeOpener((on('player'), {'playabilityStatus': {'status': 'ERROR'}}))
        self.assertEqual(list(YTMClient(opener=opener).player_responses(vid('a'))), [])
        self.assertEqual([call['body']['context']['client']['clientName'] for call in opener.calls],
                         ['ANDROID', 'IOS'])
        self.assertEqual([call['body'].get('params') for call in opener.calls], ['2AMB', '2AMB'])
        self.assertTrue(all(call['url'].startswith('https://www.youtube.com/youtubei/v1/player?key=')
                            for call in opener.calls))
        self.assertEqual(opener.calls[0]['body']['videoId'], vid('a'))
        self.assertTrue(opener.calls[0]['body']['contentCheckOk'])

    def test_transport_and_json_failures_raise_innertube_error(self):
        failing = FakeOpener((on('browse'), urllib.error.HTTPError('u', 500, 'err', {}, None)))
        with self.assertRaises(InnertubeError):
            YTMClient(opener=failing).get_album('MPREb_x')
        broken = FakeOpener((on('browse'), b'<html>'))
        with self.assertRaises(InnertubeError):
            YTMClient(opener=broken).get_album('MPREb_x')
        listing = FakeOpener((on('browse'), b'[]'))
        with self.assertRaises(InnertubeError):
            YTMClient(opener=listing).get_album('MPREb_x')


class SearchTests(unittest.TestCase):
    def unfiltered_page(self):
        card = {'musicCardShelfRenderer': {
            'title': {'runs': [run('Top Artist', browse_nav('UCtop', 'ARTIST'))]},
            'subtitle': {'runs': joined('Artist', '10M subscribers')},
            'thumbnail': thumbs(),
            'contents': [song_item(vid('card'), 'Card Song', joined('Song', [artist_run('Top Artist', 'UCtop')]))]}}
        songs = shelf([
            song_item(vid('s1'), 'First Song', joined(
                'Song', [artist_run('Singer', 'UCsinger'), run(' & '), artist_run('Guest', 'UCguest')],
                [album_run('Record', 'MPREb_rec')], '3:45')),
            song_item(None, 'Unavailable', joined('Song', 'Nobody', '1:00')),
        ])
        videos = shelf([song_item(vid('v1'), 'Clip', joined('Video', [artist_run('Singer', 'UCsinger')],
                                                         '1.2B views', '4:13'), video_type='OMV')])
        albums = shelf([collection_item('MPREb_rec', 'ALBUM', 'Record', joined(
            'Album', [artist_run('Singer', 'UCsinger')], '2019'))])
        artists = shelf([collection_item('UCsinger', 'ARTIST', 'Singer', joined('Artist', '5M subscribers'))])
        playlists = shelf([collection_item('VLPLmix', 'PLAYLIST', 'Mix', joined('Playlist', 'Curator', '1M views')),
                           collection_item('UCuser', 'USER_CHANNEL', 'Some Profile', joined('Profile', 'x'))])
        return search_page(card, songs, videos, albums, artists, playlists)

    def test_unfiltered_search_classifies_results(self):
        opener = FakeOpener((on('search'), self.unfiltered_page()))
        results = YTMClient(opener=opener).search('singer')
        self.assertEqual([t['video_id'] for t in results['tracks']], [vid('card'), vid('s1')])
        song = results['tracks'][1]
        self.assertEqual(song['title'], 'First Song')
        self.assertEqual(song['artist'], 'Singer, Guest')
        self.assertEqual(song['artist_id'], 'UCsinger')
        self.assertEqual((song['album'], song['album_id']), ('Record', 'MPREb_rec'))
        self.assertEqual(song['duration'], 225)
        self.assertFalse(song['is_video'])
        self.assertEqual(song['thumbnail'], ART_HI)
        video = results['videos'][0]
        self.assertEqual((video['video_id'], video['is_video'], video['duration']), (vid('v1'), True, 253))
        self.assertEqual(video['artist'], 'Singer')
        self.assertEqual([(a['id'], a['title'], a['subtitle']) for a in results['artists']],
                         [('UCtop', 'Top Artist', '10M subscribers'), ('UCsinger', 'Singer', '5M subscribers')])
        album = results['albums'][0]
        self.assertEqual((album['id'], album['subtitle'], album['year'], album['type']),
                         ('MPREb_rec', 'Singer', 2019, 'album'))
        playlist = results['playlists'][0]
        self.assertEqual((playlist['id'], playlist['playlist_id'], playlist['subtitle']),
                         ('PLmix', 'PLmix', 'Curator \u2022 1M views'))
        self.assertEqual(len(results['playlists']), 1)
        self.assertEqual(len(opener.calls), 1)

    def test_filtered_search_follows_continuations_until_limit(self):
        def page(prefix, count, token):
            items = [song_item(vid('%s%d' % (prefix, n)), 'Song %s%d' % (prefix, n),
                               joined([artist_run('Singer', 'UCsinger')], '3:00')) for n in range(count)]
            return items, token

        first_items, _ = page('a', 3, 'TOKEN1')
        second_items, _ = page('b', 3, 'TOKEN2')
        opener = FakeOpener(
            (on_ctoken('search', 'TOKEN1'), {'continuationContents': {'musicShelfContinuation': {
                'contents': second_items,
                'continuations': [{'nextContinuationData': {'continuation': 'TOKEN2'}}]}}}),
            (on('search'), search_page(shelf(first_items, continuation='TOKEN1'))))
        results = YTMClient(opener=opener).search('singer', filter_type='songs', limit=5)
        self.assertEqual(len(results['tracks']), 5)
        self.assertEqual(results['videos'], [])
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(opener.calls[0]['body']['params'], innertube.SEARCH_PARAMS['songs'])
        self.assertEqual(opener.calls[1]['query']['continuation'], 'TOKEN1')
        self.assertEqual(opener.calls[1]['body']['query'], 'singer')

    def test_filter_forces_category(self):
        item = song_item(vid('x'), 'Clip', joined([artist_run('Singer', 'UCs')], '3:00'), video_type='ATV')
        opener = FakeOpener((on('search'), search_page(shelf([item]))))
        results = YTMClient(opener=opener).search('clip', filter_type='videos')
        self.assertEqual([v['is_video'] for v in results['videos']], [True])
        self.assertEqual(results['tracks'], [])

    def test_unknown_filter_and_empty_query(self):
        opener = FakeOpener()
        with self.assertRaises(ValueError):
            YTMClient(opener=opener).search('x', filter_type='podcasts')
        self.assertEqual(YTMClient(opener=opener).search('  ')['tracks'], [])
        self.assertEqual(opener.calls, [])


def album_page():
    header = {'musicResponsiveHeaderRenderer': {
        'title': {'runs': [run('Record')]},
        'subtitle': {'runs': joined('Album', '2019')},
        'straplineTextOne': {'runs': [artist_run('Singer', 'UCsinger')]},
        'secondSubtitle': {'runs': [run('3 songs'), SEP, run('10 minutes')]},
        'thumbnail': thumbs(),
        'buttons': [{'musicPlayButtonRenderer': {'playNavigationEndpoint': {
            'watchPlaylistEndpoint': {'playlistId': 'OLAK5uy_album123'}}}}]}}
    tracks = shelf([
        song_item(vid('t1'), 'Intro', [], duration='1:00', index=1, columns=[[]]),
        song_item(None, 'Greyed Out', [], duration='2:00', index=2, columns=[[]]),
        song_item(vid('t3'), 'Duet', [artist_run('Singer', 'UCsinger'), run(' & '), artist_run('Guest', 'UCg')],
                  duration='3:00', index=3),
    ])
    other = carousel('Other versions', [two_row('MPREb_dlx', 'ALBUM', 'Record (Deluxe)', joined('Album', '2020'))])
    return two_column(header, tracks, other)


class AlbumTests(unittest.TestCase):
    def test_album_attaches_album_metadata_to_tracks(self):
        opener = FakeOpener((on('browse', browseId='MPREb_rec'), album_page()))
        result = YTMClient(opener=opener).get_album('MPREb_rec')
        album = result['album']
        self.assertEqual((album['id'], album['title'], album['subtitle'], album['year']),
                         ('MPREb_rec', 'Record', 'Singer', 2019))
        self.assertEqual((album['playlist_id'], album['artist_id'], album['track_count']),
                         ('OLAK5uy_album123', 'UCsinger', 2))
        self.assertEqual(album['thumbnail'], ART_HI)
        tracks = result['tracks']
        self.assertEqual([t['video_id'] for t in tracks], [vid('t1'), vid('t3')])
        self.assertEqual([t['track_number'] for t in tracks], [1, 3])
        for track in tracks:
            self.assertEqual((track['album'], track['album_id'], track['year'], track['thumbnail']),
                             ('Record', 'MPREb_rec', 2019, ART_HI))
        self.assertEqual((tracks[0]['artist'], tracks[0]['artist_id']), ('Singer', 'UCsinger'))
        self.assertEqual(tracks[1]['artist'], 'Singer, Guest')
        self.assertEqual(tracks[0]['duration'], 60)

    def test_empty_album_raises(self):
        with self.assertRaises(InnertubeError):
            YTMClient(opener=FakeOpener((on('browse'), {}))).get_album('MPREb_none')


def artist_page():
    header = {'musicImmersiveHeaderRenderer': {
        'title': {'runs': [run('Singer')]},
        'description': {'runs': [run('Biography')]},
        'thumbnail': {'musicThumbnailRenderer': {'thumbnail': {'thumbnails': [
            {'url': 'https://lh3.googleusercontent.com/banner=w540-h225-p-l90-rj', 'width': 540, 'height': 225}]}}},
        'subscriptionButton': {'subscribeButtonRenderer': {
            'channelId': 'UCsinger', 'subscriberCountText': {'runs': [run('5M')]}}}}}
    top = shelf([song_item(vid('top1'), 'Hit', joined([], '1.2B plays'), columns=[[run('1.2B plays')]])],
                title=run('Top songs', browse_nav('VLOLAK5uy_top', 'PLAYLIST')))
    albums = carousel('Albums', [
        two_row('MPREb_old', 'ALBUM', 'Old Album', [run('2015')]),
        two_row('MPREb_new', 'ALBUM', 'New Album', [run('2022')]),
    ], more=browse_nav('MPADUCsinger', None, params='albums-params'))
    singles = carousel('Singles & EPs', [two_row('MPREb_single', 'ALBUM', 'Single', joined('Single', '2022'))])
    videos = carousel('Videos', [two_row(None, None, 'Clip', [run('Singer')], video_id=vid('clip'))])
    related = carousel('Fans might also like', [two_row('UCother', 'ARTIST', 'Other', [run('1M subscribers')])])
    data = section_list(top, albums, singles, videos, related)
    data['header'] = header
    return data


class ArtistTests(unittest.TestCase):
    def test_artist_page(self):
        opener = FakeOpener((on('browse', browseId='UCsinger'), artist_page()))
        result = YTMClient(opener=opener).get_artist('UCsinger')
        artist = result['artist']
        self.assertEqual((artist['id'], artist['title'], artist['subtitle'], artist['playlist_id']),
                         ('UCsinger', 'Singer', '5M', 'OLAK5uy_top'))
        self.assertEqual(artist['description'], 'Biography')
        self.assertIn('=w540-h225-p', artist['thumbnail'])
        self.assertEqual([(t['video_id'], t['artist'], t['artist_id']) for t in result['top_songs']],
                         [(vid('top1'), 'Singer', 'UCsinger')])
        self.assertEqual([(a['id'], a['year'], a['subtitle']) for a in result['albums']],
                         [('MPREb_old', 2015, 'Singer'), ('MPREb_new', 2022, 'Singer')])
        self.assertEqual([a['id'] for a in result['singles']], ['MPREb_single'])

    def test_all_tracks_merges_newest_first_and_deduplicates(self):
        def album(title, year, songs):
            header = {'musicResponsiveHeaderRenderer': {
                'title': {'runs': [run(title)]}, 'subtitle': {'runs': joined('Album', str(year))},
                'straplineTextOne': {'runs': [artist_run('Singer', 'UCsinger')]}, 'thumbnail': thumbs()}}
            items = [song_item(video_id, name, [], duration=length, index=n + 1, columns=[[]])
                     for n, (video_id, name, length) in enumerate(songs)]
            return two_column(header, shelf(items))

        grid = {'contents': {'singleColumnBrowseResultsRenderer': {'tabs': [{'tabRenderer': {'content': {
            'sectionListRenderer': {'contents': [{'gridRenderer': {'items': [
                two_row('MPREb_old', 'ALBUM', 'Old Album', [run('2015')]),
                two_row('MPREb_new', 'ALBUM', 'New Album', [run('2022')]),
                two_row('MPREb_mid', 'ALBUM', 'Mid Album', [run('2018')]),
                two_row('MPREb_bad', 'ALBUM', 'Broken', [run('2010')]),
            ]}}]}}}}]}}}
        opener = FakeOpener(
            (on('browse', browseId='UCsinger'), artist_page()),
            (on('browse', browseId='MPADUCsinger', params='albums-params'), grid),
            (on('browse', browseId='MPREb_new'), album('New Album', 2022, [
                (vid('n1'), 'Hit', '3:00'), (vid('n2'), 'Fresh', '4:00')])),
            (on('browse', browseId='MPREb_single'), album('Single', 2022, [
                (vid('s1'), 'Fresh ', '4:01'), (vid('s2'), 'B-Side', '2:00')])),
            (on('browse', browseId='MPREb_mid'), album('Mid Album', 2018, [
                (vid('n1'), 'Hit (Remaster)', '3:30'), (vid('m2'), 'Middle', '3:10')])),
            (on('browse', browseId='MPREb_old'), album('Old Album', 2015, [(vid('o1'), 'hit', '3:01')])),
            (on('browse', browseId='MPREb_bad'), urllib.error.URLError('down')),
        )
        client = YTMClient(opener=opener)
        tracks = client.get_artist_all_tracks('UCsinger')
        self.assertEqual([t['video_id'] for t in tracks],
                         [vid('n1'), vid('n2'), vid('s2'), vid('m2')])
        self.assertEqual(tracks[2]['album'], 'Single')

        opener.calls[:] = []
        capped = client.get_artist_all_tracks('UCsinger', max_albums=1)
        self.assertEqual([t['video_id'] for t in capped], [vid('n1'), vid('n2')])
        album_calls = [c['body']['browseId'] for c in opener.calls if c['body']['browseId'].startswith('MPREb')]
        self.assertEqual(album_calls, ['MPREb_new'])

    def test_all_tracks_falls_back_to_top_songs(self):
        data = section_list(shelf([song_item(vid('top1'), 'Hit', [artist_run('Singer', 'UCsinger')])]))
        opener = FakeOpener((on('browse', browseId='UCsinger'), data))
        self.assertEqual([t['video_id'] for t in YTMClient(opener=opener).get_artist_all_tracks('UCsinger')],
                         [vid('top1')])


def playlist_track(n):
    return song_item(vid('p%d' % n), 'Track %d' % n, joined(
        [artist_run('Singer', 'UCsinger')], [album_run('Record', 'MPREb_rec')]), duration='3:00')


class PlaylistTests(unittest.TestCase):
    def playlist_page(self, count, token):
        contents = [playlist_track(n) for n in range(count)]
        contents.append({'continuationItemRenderer': {'continuationEndpoint': {
            'continuationCommand': {'token': token}}}})
        header = {'musicResponsiveHeaderRenderer': {
            'title': {'runs': [run('Road Trip')]},
            'subtitle': {'runs': joined('Playlist', '2024')},
            'straplineTextOne': {'runs': [run('Curator')]},
            'secondSubtitle': {'runs': [run('1,234 songs')]},
            'description': {'musicDescriptionShelfRenderer': {'description': {'runs': [run('Long drive')]}}},
            'thumbnail': thumbs()}}
        return two_column(header, {'musicPlaylistShelfRenderer': {'contents': contents}})

    def test_follows_hidden_continuations_until_limit(self):
        second = {'onResponseReceivedActions': [{'appendContinuationItemsAction': {'continuationItems': [
            playlist_track(n) for n in range(100, 103)] + [{'continuationItemRenderer': {
                'continuationEndpoint': {'continuationCommand': {'token': 'PAGE3'}}}}]}}]}
        third = {'onResponseReceivedActions': [{'appendContinuationItemsAction': {'continuationItems': [
            playlist_track(n) for n in range(200, 210)]}}]}
        opener = FakeOpener(
            (on('browse', continuation='PAGE2'), second),
            (on('browse', continuation='PAGE3'), third),
            (on('browse', browseId='VLPLroad'), self.playlist_page(4, 'PAGE2')))
        result = YTMClient(opener=opener).get_playlist('VLPLroad', limit=9)
        self.assertEqual(len(result['tracks']), 9)
        self.assertEqual(result['tracks'][4]['video_id'], vid('p100'))
        self.assertEqual([c['body'].get('continuation') for c in opener.calls], [None, 'PAGE2', 'PAGE3'])
        playlist = result['playlist']
        self.assertEqual((playlist['id'], playlist['title'], playlist['subtitle'], playlist['track_count']),
                         ('PLroad', 'Road Trip', 'Curator', 1234))
        self.assertEqual(playlist['description'], 'Long drive')

    def test_never_follows_suggestions(self):
        page = self.playlist_page(2, 'PAGE2')
        del page['contents']['twoColumnBrowseResultsRenderer']['secondaryContents'][
            'sectionListRenderer']['contents'][0]['musicPlaylistShelfRenderer']['contents'][-1]
        opener = FakeOpener((on('browse', browseId='VLPLroad'), page))
        self.assertEqual(len(YTMClient(opener=opener).get_playlist('PLroad')['tracks']), 2)
        self.assertEqual(len(opener.calls), 1)

    def test_data_api_fallback_for_private_playlist(self):
        liked = [models.normalize_track({'video_id': vid('liked'), 'title': 'Liked'})]
        oauth = FakeOAuth(playlist=liked)
        opener = FakeOpener((on('browse'), urllib.error.HTTPError('u', 404, 'nf', {}, None)))
        result = YTMClient(oauth=oauth, opener=opener).get_playlist('LM', limit=50)
        self.assertEqual(result['tracks'], liked)
        self.assertEqual(oauth.requests, [('playlist', 'LM', 50)])
        self.assertEqual(result['playlist']['id'], 'LM')

    def test_signed_out_error_propagates(self):
        opener = FakeOpener((on('browse'), urllib.error.HTTPError('u', 404, 'nf', {}, None)))
        with self.assertRaises(InnertubeError):
            YTMClient(oauth=FakeOAuth(signed_in=False), opener=opener).get_playlist('PLprivate')


class RadioTests(unittest.TestCase):
    def radio_page(self):
        seed = panel_item(vid('seed'), 'Seed', joined(
            [artist_run('Singer', 'UCsinger')], [album_run('Record', 'MPREb_rec')], '2019'))
        wrapped = {'playlistPanelVideoWrapperRenderer': {
            'primaryRenderer': {'playlistPanelVideoRenderer': panel_item(
                vid('song2'), 'Second', joined([artist_run('Other', 'UCother')]))},
            'counterpart': [{'counterpartRenderer': {'playlistPanelVideoRenderer': panel_item(
                vid('mv2'), 'Second (Video)', joined([artist_run('Other', 'UCother')]), video_type='OMV')}}]}}
        return {'contents': {'singleColumnMusicWatchNextResultsRenderer': {'tabbedRenderer': {
            'watchNextTabbedResultsRenderer': {'tabs': [{'tabRenderer': {'content': {'musicQueueRenderer': {
                'content': {'playlistPanelRenderer': {
                    'contents': [{'playlistPanelVideoRenderer': seed}, wrapped],
                    'continuations': [{'nextRadioContinuationData': {'continuation': 'RADIO2'}}]}}}}}}]}}}}}

    def test_radio_queue_with_counterparts_and_continuation(self):
        more = {'continuationContents': {'playlistPanelContinuation': {'contents': [
            {'playlistPanelVideoRenderer': panel_item(vid('seed'), 'Seed', [])},
            {'playlistPanelVideoRenderer': panel_item(vid('song3'), 'Third', joined([artist_run('X', 'UCx')]))},
            {'playlistPanelVideoRenderer': panel_item(vid('song4'), 'Fourth', joined([artist_run('X', 'UCx')]))},
        ]}}}
        opener = FakeOpener((on_ctoken('next', 'RADIO2'), more), (on('next'), self.radio_page()))
        tracks = YTMClient(opener=opener).get_radio(vid('seed'), limit=3)
        self.assertEqual([t['video_id'] for t in tracks], [vid('seed'), vid('song2'), vid('song3')])
        seed = tracks[0]
        self.assertEqual((seed['artist'], seed['album'], seed['album_id'], seed['year'], seed['duration']),
                         ('Singer', 'Record', 'MPREb_rec', 2019, 210))
        self.assertEqual(tracks[1]['video_counterpart_id'], vid('mv2'))
        body = opener.calls[0]['body']
        self.assertEqual((body['videoId'], body['playlistId']), (vid('seed'), 'RDAMVM' + vid('seed')))
        self.assertEqual(opener.calls[1]['query']['continuation'], 'RADIO2')

    def test_invalid_video_id(self):
        with self.assertRaises(ValueError):
            YTMClient(opener=FakeOpener()).get_radio('bad id')


class ChartsExploreTests(unittest.TestCase):
    def test_charts_read_chart_playlists(self):
        charts = section_list(
            carousel('Video charts', [two_row('VLPLvideos', 'PLAYLIST', 'Top 100 Music Videos United States',
                                              [run('Chart')])]),
            carousel('Top songs', [two_row('VLPLsongs', 'PLAYLIST', 'Top 100 Songs United States', [run('Chart')])]),
            shelf([collection_item('UCa', 'ARTIST', 'Chart Artist', joined('1M subscribers'))]))

        def playlist(prefix):
            return {'contents': {'singleColumnBrowseResultsRenderer': {'tabs': [{'tabRenderer': {'content': {
                'sectionListRenderer': {'contents': [{'musicPlaylistShelfRenderer': {'contents': [
                    song_item(vid(prefix), prefix, joined([artist_run('A', 'UCa')]))]}}]}}}}]}}}

        opener = FakeOpener(
            (on('browse', browseId='VLPLsongs'), playlist('song')),
            (on('browse', browseId='VLPLvideos'), playlist('video')),
            (on('browse', browseId='FEmusic_charts'), charts))
        result = YTMClient('de', 'DE', opener=opener).get_charts('DE')
        self.assertEqual([t['video_id'] for t in result['songs']], [vid('song')])
        self.assertEqual([(t['video_id'], t['is_video']) for t in result['videos']], [(vid('video'), True)])
        self.assertEqual([a['id'] for a in result['artists']], ['UCa'])
        self.assertEqual([p['id'] for p in result['playlists']], ['PLvideos', 'PLsongs'])
        first = opener.calls[0]['body']
        self.assertEqual(first['formData'], {'selectedValues': ['DE']})
        self.assertEqual(first['context']['client']['hl'], 'en')

    def test_explore_new_releases_and_moods(self):
        def mood(title, params):
            return {'musicNavigationButtonRenderer': {'buttonText': {'runs': [run(title)]}, 'clickCommand': {
                'browseEndpoint': {'browseId': 'FEmusic_moods_and_genres_category', 'params': params}}}}

        data = section_list(
            {'gridRenderer': {'items': [{'musicNavigationButtonRenderer': {
                'buttonText': {'runs': [run('Moods & genres')]},
                'clickCommand': {'browseEndpoint': {'browseId': 'FEmusic_moods_and_genres'}}}}]}},
            carousel('Albums for you', [two_row('MPREb_rec', 'ALBUM', 'Recommended', [run('2020')])]),
            carousel('New albums & singles', [two_row('MPREb_new', 'ALBUM', 'Fresh', joined(
                'Album', [artist_run('Singer', 'UCs')]))], more=browse_nav('FEmusic_new_releases_albums')),
            carousel('Moods & genres', [mood('Chill', 'p-chill'), mood('Focus', 'p-focus')],
                     more=browse_nav('FEmusic_moods_and_genres')))
        opener = FakeOpener((on('browse', browseId='FEmusic_explore'), data))
        result = YTMClient(opener=opener).get_explore()
        self.assertEqual([(a['id'], a['subtitle']) for a in result['new_releases']], [('MPREb_new', 'Singer')])
        self.assertEqual([(m['title'], m['params']) for m in result['moods']],
                         [('Chill', 'p-chill'), ('Focus', 'p-focus')])

    def test_mood_playlists(self):
        data = section_list({'gridRenderer': {'items': [
            two_row('VLRDCLAK1', 'PLAYLIST', 'Chill Hits', [run('YouTube Music')]),
            two_row('VLRDCLAK1', 'PLAYLIST', 'Chill Hits', [run('YouTube Music')]),
            two_row('VLRDCLAK2', 'PLAYLIST', 'Chill Mix', [run('YouTube Music')])]}})
        opener = FakeOpener((on('browse', browseId='FEmusic_moods_and_genres_category', params='p-chill'), data))
        playlists = YTMClient(opener=opener).get_mood_playlists('p-chill')
        self.assertEqual([(p['id'], p['subtitle']) for p in playlists],
                         [('RDCLAK1', 'YouTube Music'), ('RDCLAK2', 'YouTube Music')])


class OfficialVideoTests(unittest.TestCase):
    def find(self, items, title='Song', artist='Singer', audio_id=''):
        opener = FakeOpener((on('search'), search_page(shelf(items))))
        client = YTMClient(opener=opener)
        found = client.find_official_music_video(title, artist, audio_video_id=audio_id)
        self.assertEqual(opener.calls[0]['body']['query'], '%s %s official music video' % (artist, title))
        self.assertEqual(opener.calls[0]['body']['params'], innertube.SEARCH_PARAMS['videos'])
        return found

    def video(self, key, title, channel='Singer', video_type='UGC'):
        return song_item(vid(key), title, joined([artist_run(channel, 'UC' + key)], '1M views', '3:30'),
                         video_type=video_type)

    def test_prefers_official_video_over_variants(self):
        items = [
            self.video('live', 'Singer - Song (Live at Wembley)', video_type='OMV'),
            self.video('lyric', 'Singer - Song (Lyric Video)'),
            self.video('cover', 'Song - Singer cover', channel='Fan'),
            self.video('omv', 'Singer - Song (Official Music Video)', channel='SingerVEVO', video_type='OMV'),
            self.video('other', 'Singer - Another Song (Official Video)', video_type='OMV'),
        ]
        self.assertEqual(self.find(items), vid('omv'))

    def test_rejects_audio_id_and_unofficial_uploads(self):
        items = [
            self.video('audio', 'Singer - Song', video_type='OMV'),
            self.video('fan', 'Singer - Song', channel='Random Uploader'),
            self.video('oaudio', 'Singer - Song (Official Audio)'),
        ]
        self.assertIsNone(self.find(items, audio_id=vid('audio')))

    def test_live_version_allowed_when_title_is_live(self):
        items = [self.video('live', 'Singer - Song (Live) [Official Video]', video_type='OMV')]
        self.assertEqual(self.find(items, title='Song (Live)'), vid('live'))

    def test_featured_artists_and_wrong_artist(self):
        items = [self.video('feat', 'Singer - Song ft. Guest (Official Video)', channel='Singer'),
                 self.video('wrong', 'Impostor - Song (Official Video)', channel='Impostor')]
        self.assertEqual(self.find(items, title='Song (feat. Guest)', artist='Singer & Guest'), vid('feat'))
        self.assertIsNone(self.find(items[1:], title='Song', artist='Singer'))


def tile(content_type, content_id, title, lines, command, duration=None):
    header = {'thumbnail': {'thumbnails': [{'url': 'https://i.ytimg.com/x.jpg', 'width': 320, 'height': 180}]}}
    if duration:
        header['thumbnailOverlays'] = [{'thumbnailOverlayTimeStatusRenderer': {'text': {'simpleText': duration}}}]
    return {'tileRenderer': {
        'contentType': content_type, 'contentId': content_id, 'onSelectCommand': command,
        'metadata': {'tileMetadataRenderer': {'title': {'simpleText': title}, 'lines': [
            {'lineRenderer': {'items': [{'lineItemRenderer': {'text': {'simpleText': text}}}
                                        for text in line]}} for line in lines]}},
        'header': {'tileHeaderRenderer': header}}}


class SignedInTests(unittest.TestCase):
    def test_signed_out_returns_empty_without_requests(self):
        opener = FakeOpener()
        for oauth in (None, FakeOAuth(signed_in=False)):
            client = YTMClient(oauth=oauth, opener=opener)
            self.assertEqual(client.get_liked_songs(), [])
            self.assertEqual(client.get_library_playlists(), [])
            self.assertEqual(client.get_library_albums(), [])
            self.assertEqual(client.get_library_artists(), [])
            self.assertFalse(client.rate_song(vid('a')))
            self.assertFalse(client.subscribe_artist('UCx'))
        self.assertEqual(opener.calls, [])

    def test_liked_songs_prefer_data_api(self):
        liked = [{'video_id': vid('l1')}]
        oauth = FakeOAuth(liked=liked)
        opener = FakeOpener()
        self.assertEqual(YTMClient(oauth=oauth, opener=opener).get_liked_songs(limit=10), liked)
        self.assertEqual(oauth.requests, [('liked', 10)])
        self.assertEqual(opener.calls, [])

    def test_liked_songs_fall_back_to_tvhtml5(self):
        page = {'contents': {'tvBrowseRenderer': {'content': {'gridRenderer': {'items': [
            tile('TILE_CONTENT_TYPE_VIDEO', vid('tv1'), 'Liked Song', [['Singer', '\u2022', '1M views']],
                 {'watchEndpoint': {'videoId': vid('tv1')}}, duration='3:21')],
            'continuations': [{'nextContinuationData': {'continuation': 'TV2'}}]}}}}}
        more = {'continuationContents': {'gridContinuation': {'items': [
            tile('TILE_CONTENT_TYPE_VIDEO', vid('tv2'), 'Second', [['Other']],
                 {'watchEndpoint': {'videoId': vid('tv2')}})]}}}
        oauth = FakeOAuth(liked_error=OAuthError('quota', 403))
        opener = FakeOpener((on('browse', continuation='TV2'), more),
                            (on('browse', browseId='FEmusic_liked_videos'), page))
        tracks = YTMClient(oauth=oauth, opener=opener).get_liked_songs()
        self.assertEqual([(t['video_id'], t['artist'], t['duration']) for t in tracks],
                         [(vid('tv1'), 'Singer', 201), (vid('tv2'), 'Other', 0)])
        self.assertTrue(all(c['headers']['Authorization'] == 'Bearer tv-token' for c in opener.calls))

    def test_library_collections(self):
        playlists = {'items': [
            tile('TILE_CONTENT_TYPE_PLAYLIST', 'PLmine', 'Mine', [['You']], browse_nav('VLPLmine')),
            two_row('VLPLtwo', 'PLAYLIST', 'Two Row', [run('You')]),
            tile('TILE_CONTENT_TYPE_VIDEO', vid('x'), 'Not a playlist', [], {'watchEndpoint': {'videoId': vid('x')}})]}
        albums = {'items': [two_row('MPREb_lib', 'ALBUM', 'Saved', joined('Album', [artist_run('S', 'UCs')]))]}
        artists = {'items': [
            tile('TILE_CONTENT_TYPE_CHANNEL', 'UCartist', 'Fav Artist', [['1M subscribers']], browse_nav('UCartist')),
            collection_item('UCuser', 'USER_CHANNEL', 'Channel', [run('Profile')])]}
        opener = FakeOpener((on('browse', browseId='FEmusic_liked_playlists'), playlists),
                            (on('browse', browseId='FEmusic_liked_albums'), albums),
                            (on('browse', browseId='FEmusic_library_corpus_artists'), artists))
        client = YTMClient(oauth=FakeOAuth(), opener=opener)
        self.assertEqual([(p['id'], p['type']) for p in client.get_library_playlists()],
                         [('PLmine', 'playlist'), ('PLtwo', 'playlist')])
        self.assertEqual([(a['id'], a['subtitle']) for a in client.get_library_albums()], [('MPREb_lib', 'S')])
        self.assertEqual([(a['id'], a['type']) for a in client.get_library_artists()],
                         [('UCartist', 'artist'), ('UCuser', 'artist')])
        self.assertEqual(len(client.get_library_playlists(limit=1)), 1)

    # Failure modes of the TVHTML5 library pages (the zero-config OAuth token only works with TVHTML5):
    # 1. Artists: the TV backend answers the WEB_REMIX-only id FEmusic_library_corpus_track_artists with
    #    HTTP 400, so the whole lib:artists sync fails. The TV app's artist list is FEmusic_library_corpus_artists.
    # 2. Albums: the TV client has only VIDEO, PLAYLIST and CHANNEL tile types, so a saved album arrives as a
    #    PLAYLIST tile that opens an MPREb album page. Reading the tile type alone drops every album.
    # 3. Playlist, channel and video tiles must keep their kinds; a tile without a browse target keeps its tile type.
    # 4. An unknown page layout must be logged once per library page, with the renderer name, so that one
    #    page's log line does not hide another page's.

    @staticmethod
    def _tv_page(items, token=None):
        grid = {'items': items}
        if token:
            grid['continuations'] = [{'nextContinuationData': {'continuation': token}}]
        return {'contents': {'tvBrowseRenderer': {'content': {'tvSurfaceContentRenderer': {
            'content': {'gridRenderer': grid}}}}}}

    def test_tv_library_artists_use_the_tv_artist_list(self):
        rejected = urllib.error.HTTPError('u', 400, 'Bad Request', {}, None)
        first = self._tv_page([
            tile('TILE_CONTENT_TYPE_CHANNEL', 'UCa', 'Artist A', [['1.2M subscribers']],
                 browse_nav('UCa', 'ARTIST'))], token='ART2')
        more = {'continuationContents': {'gridContinuation': {'items': [
            tile('TILE_CONTENT_TYPE_CHANNEL', 'UCb', 'Artist B', [['900K subscribers']], browse_nav('UCb'))]}}}
        opener = FakeOpener((on('browse', browseId='FEmusic_library_corpus_track_artists'), rejected),
                            (on('browse', browseId='FEmusic_library_corpus_artists'), first),
                            (on('browse', continuation='ART2'), more))
        artists = YTMClient(oauth=FakeOAuth(), opener=opener).get_library_artists()
        self.assertEqual([(a['id'], a['title'], a['type']) for a in artists],
                         [('UCa', 'Artist A', 'artist'), ('UCb', 'Artist B', 'artist')])
        self.assertEqual([c['body'].get('browseId') or c['body'].get('continuation') for c in opener.calls],
                         ['FEmusic_library_corpus_artists', 'ART2'])

    def test_tv_library_albums_read_album_tiles(self):
        page = self._tv_page([
            tile('TILE_CONTENT_TYPE_PLAYLIST', 'OLAK5uy_one', 'First Album', [['Band', '•', '2019']],
                 browse_nav('MPREb_one', 'ALBUM')),
            tile('TILE_CONTENT_TYPE_PLAYLIST', 'OLAK5uy_two', 'Second Album', [['Singer']],
                 browse_nav('MPREb_two'))])
        opener = FakeOpener((on('browse', browseId='FEmusic_liked_albums'), page))
        albums = YTMClient(oauth=FakeOAuth(), opener=opener).get_library_albums()
        self.assertEqual([(a['id'], a['title'], a['type']) for a in albums],
                         [('MPREb_one', 'First Album', 'album'), ('MPREb_two', 'Second Album', 'album')])
        self.assertEqual(albums[0]['year'], 2019)

    def test_tv_tile_kinds(self):
        def kind(content_type, content_id, command):
            return innertube._tile(tile(content_type, content_id, 'T', [], command)['tileRenderer'])['kind']

        self.assertEqual(kind('TILE_CONTENT_TYPE_PLAYLIST', 'PLx', browse_nav('VLPLx')), 'playlist')
        self.assertEqual(kind('TILE_CONTENT_TYPE_PLAYLIST', 'PLx', browse_nav('VLPLx', 'PLAYLIST')), 'playlist')
        self.assertEqual(kind('TILE_CONTENT_TYPE_PLAYLIST', 'PLx', {}), 'playlist')
        self.assertEqual(kind('TILE_CONTENT_TYPE_PLAYLIST', 'x', browse_nav('MPREb_x', 'ALBUM')), 'album')
        self.assertEqual(kind('TILE_CONTENT_TYPE_CHANNEL', 'UCx', browse_nav('UCx')), 'artist')
        self.assertEqual(kind('TILE_CONTENT_TYPE_CHANNEL', 'UCx', {}), 'artist')
        self.assertEqual(kind('TILE_CONTENT_TYPE_VIDEO', vid('v'), watch_nav(vid('v'))), 'track')

    def test_unknown_tv_layout_is_logged_once_per_library_page(self):
        odd = {'contents': {'tvBrowseRenderer': {'content': {'tvSurfaceContentRenderer': {
            'content': {'sectionListRenderer': {'contents': []}}}}}}}
        opener = FakeOpener((on('browse', browseId='FEmusic_liked_albums'), odd),
                            (on('browse', browseId='FEmusic_liked_playlists'), odd))
        logs = []
        client = YTMClient(oauth=FakeOAuth(), opener=opener, log=logs.append)
        for _ in range(2):
            self.assertEqual(client.get_library_albums(), [])
            self.assertEqual(client.get_library_playlists(), [])
        self.assertEqual(logs, [
            'Unknown TV library page layout for FEmusic_liked_albums (sectionListRenderer); '
            'parsing the whole response; structure: '
            '{tvSurfaceContentRenderer{content{sectionListRenderer{contents[0]}}}}',
            'Unknown TV library page layout for FEmusic_liked_playlists (sectionListRenderer); '
            'parsing the whole response; structure: '
            '{tvSurfaceContentRenderer{content{sectionListRenderer{contents[0]}}}}'])

    # Failure modes of a tabbed TVHTML5 library page (tvSecondaryNavRenderer, as the TV artist list):
    # 5. A tab loads the tab content on demand, so a walk of the first response finds no tiles: the tab's
    #    browse endpoint (browseId + params) or the tab's reload continuation must be requested.
    # 6. Only tabs of the same library page are requested, each once and only a few: a tab that opens another
    #    page (for example liked songs) would import that page's channels as library artists.
    # 7. In the TV subscriptions layout every tab stands for one channel. Those tabs are the artists; a
    #    request per channel tab would read the channel's own feed (and the related channels) instead.
    # 8. Several tabs can carry inline grids with their own continuations; each grid must be read in full.
    # 9. A page with no items must log the page structure once per library page, without titles, names,
    #    thumbnails or IDs of the user's items.

    @staticmethod
    def _nav_page(*tabs):
        return {'contents': {'tvBrowseRenderer': {'content': {'tvSecondaryNavRenderer': {'sections': [
            {'tvSecondaryNavSectionRenderer': {'tabs': [{'tabRenderer': tab} for tab in tabs]}}]}}}}}

    @staticmethod
    def _nav_tab(title, endpoint=None, items=None, token=None, reload=None, selected=False, thumbnail=None):
        tab = {'title': title}
        if selected:
            tab['selected'] = True
        if endpoint:
            tab['endpoint'] = endpoint
        if thumbnail:
            tab['thumbnail'] = {'thumbnails': [{'url': thumbnail, 'width': 88, 'height': 88}]}
        surface = {}
        if items is not None:
            grid = {'items': items}
            if token:
                grid['continuations'] = [{'nextContinuationData': {'continuation': token}}]
            surface['content'] = {'gridRenderer': grid}
        if reload:
            surface['continuation'] = {'reloadContinuationData': {'continuation': reload}}
        if surface:
            tab['content'] = {'tvSurfaceContentRenderer': surface}
        return tab

    @staticmethod
    def _channel(channel_id, name):
        return tile('TILE_CONTENT_TYPE_CHANNEL', channel_id, name, [['1M subscribers']], browse_nav(channel_id))

    def test_tv_artist_tabs_read_every_inline_grid(self):
        page = self._nav_page(
            self._nav_tab('Recent', browse_nav('FEmusic_library_corpus_artists'), selected=True,
                          items=[self._channel('UCa', 'Artist A')], token='A2'),
            self._nav_tab('A-Z', browse_nav('FEmusic_library_corpus_artists', params='AZ'),
                          items=[self._channel('UCb', 'Artist B')], token='B2'))
        more_a = {'continuationContents': {'gridContinuation': {'items': [self._channel('UCc', 'Artist C')]}}}
        more_b = {'continuationContents': {'gridContinuation': {'items': [self._channel('UCd', 'Artist D')]}}}
        opener = FakeOpener((on('browse', browseId='FEmusic_library_corpus_artists'), page),
                            (on('browse', continuation='A2'), more_a),
                            (on('browse', continuation='B2'), more_b))
        artists = YTMClient(oauth=FakeOAuth(), opener=opener).get_library_artists()
        self.assertEqual(sorted(a['id'] for a in artists), ['UCa', 'UCb', 'UCc', 'UCd'])
        self.assertTrue(all(a['type'] == 'artist' for a in artists))
        self.assertEqual(sorted(c['body'].get('browseId') or c['body'].get('continuation') for c in opener.calls),
                         ['A2', 'B2', 'FEmusic_library_corpus_artists'])

    def test_tv_artist_tab_without_content_is_browsed_once_with_its_params(self):
        page = self._nav_page(
            self._nav_tab('All', browse_nav('FEmusic_library_corpus_artists'), selected=True,
                          items=[tile('TILE_CONTENT_TYPE_VIDEO', vid('v'), 'Song', [['Singer']], watch_nav(vid('v')))]),
            self._nav_tab('Artists', browse_nav('FEmusic_library_corpus_artists', params='TAB2')),
            self._nav_tab('Artists again', browse_nav('FEmusic_library_corpus_artists', params='TAB2')),
            self._nav_tab('Liked songs', browse_nav('FEmusic_liked_videos')),
            self._nav_tab('Channel', browse_nav('UCelsewhere')))
        tab_page = self._tv_page([self._channel('UCa', 'Artist A')], token='T2')
        more = {'continuationContents': {'gridContinuation': {'items': [self._channel('UCb', 'Artist B')]}}}
        opener = FakeOpener((on('browse', browseId='FEmusic_library_corpus_artists', params='TAB2'), tab_page),
                            (on('browse', browseId='FEmusic_library_corpus_artists', params=None), page),
                            (on('browse', continuation='T2'), more))
        artists = YTMClient(oauth=FakeOAuth(), opener=opener).get_library_artists()
        self.assertEqual([(a['id'], a['title'], a['type']) for a in artists],
                         [('UCa', 'Artist A', 'artist'), ('UCb', 'Artist B', 'artist')])
        self.assertEqual([(c['body'].get('browseId'), c['body'].get('params'), c['body'].get('continuation'))
                          for c in opener.calls],
                         [('FEmusic_library_corpus_artists', None, None),
                          ('FEmusic_library_corpus_artists', 'TAB2', None),
                          (None, None, 'T2')])

    def test_tv_artist_tab_reload_continuation_is_requested(self):
        page = self._nav_page(self._nav_tab('Artists', browse_nav('FEmusic_library_corpus_artists', params='P'),
                                            reload='RELOAD1', selected=True))
        surface = {'continuationContents': {'tvSurfaceContentContinuation': {'content': {'gridRenderer': {
            'items': [self._channel('UCa', 'Artist A')],
            'continuations': [{'nextContinuationData': {'continuation': 'R2'}}]}}}}}
        more = {'continuationContents': {'gridContinuation': {'items': [self._channel('UCb', 'Artist B')]}}}
        opener = FakeOpener((on('browse', browseId='FEmusic_library_corpus_artists', params=None), page),
                            (on('browse', continuation='RELOAD1'), surface),
                            (on('browse', continuation='R2'), more))
        artists = YTMClient(oauth=FakeOAuth(), opener=opener).get_library_artists()
        self.assertEqual([a['id'] for a in artists], ['UCa', 'UCb'])
        self.assertEqual([c['body'].get('browseId') or c['body'].get('continuation') for c in opener.calls],
                         ['FEmusic_library_corpus_artists', 'RELOAD1', 'R2'])

    def test_tv_tab_requests_are_bounded_and_a_failed_reload_falls_back_to_the_endpoint(self):
        rejected = urllib.error.HTTPError('u', 400, 'Bad Request', {}, None)
        tabs = [self._nav_tab('Artists', browse_nav('FEmusic_library_corpus_artists', params='P0'),
                              reload='BROKEN', selected=True)]
        tabs += [self._nav_tab('Tab %d' % i, browse_nav('FEmusic_library_corpus_artists', params='P%d' % i))
                 for i in range(1, 20)]
        empty = self._tv_page([])
        opener = FakeOpener((on('browse', continuation='BROKEN'), rejected),
                            (on('browse', browseId='FEmusic_library_corpus_artists', params='P0'),
                             self._tv_page([self._channel('UCa', 'Artist A')])),
                            (on('browse', browseId='FEmusic_library_corpus_artists', params=None),
                             self._nav_page(*tabs)),
                            (on('browse', browseId='FEmusic_library_corpus_artists'), empty))
        logs = []
        artists = YTMClient(oauth=FakeOAuth(), opener=opener, log=logs.append).get_library_artists()
        self.assertEqual([a['id'] for a in artists], ['UCa'])
        requests = [c['body'].get('params') or c['body'].get('continuation') for c in opener.calls[1:]]
        self.assertEqual(requests, ['BROKEN', 'P0'] + ['P%d' % i for i in range(1, innertube.MAX_TV_TABS - 1)])
        self.assertEqual(logs, ['TV library tab of FEmusic_library_corpus_artists did not load: '
                                'tvhtml5 browse request failed: HTTP Error 400: Bad Request'])

    def test_tv_channel_tabs_are_the_artists(self):
        channel_b = 'UC' + 'b' * 22
        params_b = urllib.parse.quote(base64.b64encode(b'\x12\x18' + channel_b.encode() + b'\x18\x01').decode())
        page = self._nav_page(
            self._nav_tab('All', browse_nav('FEmusic_library_corpus_artists'), reload='ALL', selected=True),
            self._nav_tab('Artist A', browse_nav('UCa'), thumbnail='https://yt3.ggpht.com/a=s88'),
            self._nav_tab('Artist B', browse_nav('FEmusic_library_corpus_artists', params=params_b),
                          thumbnail='https://yt3.ggpht.com/b=s88'))
        opener = FakeOpener((on('browse', browseId='FEmusic_library_corpus_artists'), page))
        artists = YTMClient(oauth=FakeOAuth(), opener=opener).get_library_artists()
        self.assertEqual([(a['id'], a['title'], a['type']) for a in artists],
                         [('UCa', 'Artist A', 'artist'), (channel_b, 'Artist B', 'artist')])
        self.assertTrue(artists[0]['thumbnail'].startswith('https://yt3.ggpht.com/a'))
        self.assertEqual(len(opener.calls), 1)

    def test_empty_tv_library_page_logs_its_structure_once_without_user_data(self):
        page = self._nav_page(
            self._nav_tab('Recent', browse_nav('FEmusic_library_corpus_artists'), selected=True,
                          items=[tile('TILE_CONTENT_TYPE_VIDEO', vid('secret'), 'Secret Song', [['Secret Singer']],
                                      watch_nav(vid('secret')))]),
            self._nav_tab('Private Artist', browse_nav('FEmusic_library_corpus_artists', params='SECRETPARAMS'),
                          thumbnail='https://secret.example/avatar.jpg'),
            self._nav_tab('Liked songs', browse_nav('FEmusic_liked_videos')))
        opener = FakeOpener((on('browse', browseId='FEmusic_library_corpus_artists'), page))
        logs = []
        client = YTMClient(oauth=FakeOAuth(), opener=opener, log=logs.append)
        self.assertEqual(client.get_library_artists(), [])
        self.assertEqual(client.get_library_artists(), [])
        self.assertEqual(len(logs), 1)
        line = logs[0]
        self.assertTrue(line.startswith('TV library page FEmusic_library_corpus_artists returned no items; '
                                        'structure: {tvSecondaryNavRenderer{sections[1]'), line)
        self.assertIn('tabs=3', line)
        self.assertIn('FEmusic_liked_videos', line)
        for private in ('Secret', 'secret', 'SECRETPARAMS', 'Private', vid('secret'), 'Recent', 'Liked songs'):
            self.assertNotIn(private, line)

    def test_rate_and_subscribe_endpoints(self):
        opener = FakeOpener((lambda call: True, {}))
        client = YTMClient(oauth=FakeOAuth(), opener=opener)
        self.assertTrue(client.rate_song(vid('a'), 'LIKE'))
        self.assertTrue(client.rate_song(vid('a'), 'indifferent'))
        self.assertTrue(client.rate_song(vid('a'), 'DISLIKE'))
        self.assertTrue(client.subscribe_artist('UCx'))
        self.assertTrue(client.subscribe_artist('UCx', subscribe=False))
        self.assertEqual([c['path'] for c in opener.calls], [
            '/youtubei/v1/like/like', '/youtubei/v1/like/removelike', '/youtubei/v1/like/dislike',
            '/youtubei/v1/subscription/subscribe', '/youtubei/v1/subscription/unsubscribe'])
        self.assertEqual(opener.calls[0]['body']['target'], {'videoId': vid('a')})
        self.assertEqual(opener.calls[3]['body']['channelIds'], ['UCx'])
        with self.assertRaises(ValueError):
            client.rate_song(vid('a'), 'LOVE')

    def test_action_failure_returns_false(self):
        opener = FakeOpener((lambda call: True, urllib.error.HTTPError('u', 401, 'no', {}, None)))
        self.assertFalse(YTMClient(oauth=FakeOAuth(), opener=opener).rate_song(vid('a')))


def audio_format(itag, mime, bitrate, url=True, **extra):
    fmt = {'itag': itag, 'mimeType': mime, 'bitrate': bitrate, 'approxDurationMs': '215000'}
    if url:
        fmt['url'] = 'https://rr.googlevideo.com/%d' % itag
    else:
        fmt['signatureCipher'] = 's=abc'
    fmt.update(extra)
    return fmt


OPUS = 'audio/webm; codecs="opus"'
AAC = 'audio/mp4; codecs="mp4a.40.2"'


def player(*formats, status='OK', hls='', progressive=(), length='215'):
    return {'playabilityStatus': {'status': status},
            'videoDetails': {'videoId': vid('a'), 'lengthSeconds': length, 'title': 'T'},
            'streamingData': {'adaptiveFormats': list(formats), 'hlsManifestUrl': hls,
                              'formats': list(progressive)}}


def by_client(**replies):
    def reply(call):
        name = call['body']['context']['client']['clientName']
        value = replies.get(name, {'playabilityStatus': {'status': 'UNPLAYABLE'}})
        return value
    return (on('player'), reply)


class PlaybackTests(unittest.TestCase):
    def test_opus_prefers_251_default_track_without_drc(self):
        formats = [
            audio_format(140, AAC, 130000),
            audio_format(251, OPUS, 140000, isDrc=True),
            audio_format(251, OPUS, 135000, audioTrack={'audioIsDefault': False}),
            audio_format(250, OPUS, 70000),
            audio_format(251, OPUS, 130000, audioTrack={'audioIsDefault': True}),
            {'itag': 137, 'mimeType': 'video/mp4', 'url': 'https://v', 'bitrate': 9000000},
        ]
        opener = FakeOpener(by_client(ANDROID=player(*formats)))
        stream = YTMClient(opener=opener).resolve_audio_stream(vid('a'))
        self.assertEqual((stream['itag'], stream['bitrate'], stream['mime']), (251, 130000, 'audio/webm'))
        self.assertEqual(stream['url'], 'https://rr.googlevideo.com/251')
        self.assertEqual(stream['duration'], 215)
        self.assertEqual(stream['client'], 'android_testsuite')
        self.assertEqual(stream['headers']['User-Agent'],
                         innertube.CLIENTS['android_testsuite']['headers']['User-Agent'])
        self.assertEqual(len(opener.calls), 1)

    def test_aac_preference_and_codec_fallback(self):
        both = player(audio_format(251, OPUS, 140000), audio_format(140, AAC, 130000))
        stream = YTMClient(opener=FakeOpener(by_client(ANDROID=both))).resolve_audio_stream(vid('a'), 'aac')
        self.assertEqual((stream['itag'], stream['mime']), (140, 'audio/mp4'))
        aac_only = player(audio_format(139, AAC, 48000), audio_format(140, AAC, 130000))
        stream = YTMClient(opener=FakeOpener(by_client(ANDROID=aac_only))).resolve_audio_stream(vid('a'))
        self.assertEqual(stream['itag'], 140)

    def test_skips_ciphered_and_unplayable_clients(self):
        opener = FakeOpener(by_client(
            ANDROID=player(audio_format(251, OPUS, 140000, url=False)),
            IOS=player(audio_format(251, OPUS, 140000))))
        stream = YTMClient(opener=opener).resolve_audio_stream(vid('a'))
        self.assertEqual(stream['client'], 'ios_testsuite')
        self.assertEqual(stream['headers']['User-Agent'],
                         innertube.CLIENTS['ios_testsuite']['headers']['User-Agent'])

    def test_network_failure_of_one_client_tries_next(self):
        def reply(call):
            if call['body']['context']['client']['clientName'] == 'ANDROID':
                return urllib.error.URLError('reset')
            return player(audio_format(140, AAC, 130000))
        stream = YTMClient(opener=FakeOpener((on('player'), reply))).resolve_audio_stream(vid('a'))
        self.assertEqual(stream['client'], 'ios_testsuite')

    def test_unplayable_raises(self):
        with self.assertRaises(InnertubeError):
            YTMClient(opener=FakeOpener(by_client())).resolve_audio_stream(vid('a'))
        with self.assertRaises(InnertubeError):
            YTMClient(opener=FakeOpener(by_client())).resolve_video_playback(vid('a'))

    def test_video_playback(self):
        video = {'itag': 313, 'mimeType': 'video/webm; codecs="vp9"', 'url': 'https://v/313',
                 'initRange': {'start': '0', 'end': '219'}, 'indexRange': {'start': '220', 'end': '999'}}
        no_ranges = {'itag': 299, 'mimeType': 'video/mp4', 'url': 'https://v/299'}
        progressive = [{'itag': 18, 'url': 'https://p/18', 'height': 360},
                       {'itag': 22, 'url': 'https://p/22', 'height': 720}]
        opener = FakeOpener(by_client(
            ANDROID=player(audio_format(251, OPUS, 1, url=False)),
            IOS=player(video, no_ranges, hls='https://manifest/hls.m3u8', progressive=progressive, length='240')))
        result = YTMClient(opener=opener).resolve_video_playback(vid('a'))
        self.assertEqual([f['itag'] for f in result['adaptive_formats']], [313])
        self.assertEqual(result['hls_url'], 'https://manifest/hls.m3u8')
        self.assertEqual(result['progressive_url'], 'https://p/22')
        self.assertEqual((result['duration'], result['client']), (240, 'ios_testsuite'))
        self.assertEqual(result['headers']['User-Agent'], innertube.CLIENTS['ios_testsuite']['headers']['User-Agent'])
        self.assertEqual(result['video_details']['title'], 'T')


if __name__ == '__main__':
    unittest.main()
