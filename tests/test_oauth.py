import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))

import oauth  # noqa: E402
from oauth import OAuthError, OAuthManager  # noqa: E402
from store import Store  # noqa: E402


_NETWORK_GUARD = mock.patch('urllib.request.urlopen',
                            side_effect=AssertionError('network access in tests'))


def setUpModule():
    _NETWORK_GUARD.start()


def tearDownModule():
    _NETWORK_GUARD.stop()


def vid(n):
    return ('v%010d' % n)[:11]


class FakeForm(object):
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, fields):
        self.calls.append((url, dict(fields)))
        if not self.replies:
            raise AssertionError('Unexpected POST %s' % url)
        return self.replies.pop(0)


class FakeApi(object):
    """Data API stub: route(url, method, body) -> dict or OAuthError."""

    def __init__(self, route):
        self.route = route
        self.calls = []

    def __call__(self, url, headers, method='GET', body=None):
        self.calls.append({'url': url, 'headers': headers, 'method': method, 'body': body})
        reply = self.route(url, method, body)
        if isinstance(reply, Exception):
            raise reply
        return reply


def query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


class OAuthTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def signed_in(self, expires_at=10000.0, **extra):
        data = {'client_id': 'cid', 'client_secret': 'secret', 'access_token': 'tok',
                'refresh_token': 'refresh', 'expires_at': expires_at}
        data.update(extra)
        self.store.save_oauth(data)


class ConfigurationTests(OAuthTestCase):
    def test_not_configured_without_client(self):
        manager = OAuthManager(self.store)
        self.assertFalse(manager.is_configured())
        self.assertFalse(manager.is_signed_in())
        with self.assertRaises(OAuthError):
            manager.start_device_flow()

    def test_explicit_client_overrides_stored_values(self):
        self.store.save_oauth({'client_id': 'old', 'client_secret': 'old-secret'})
        form = FakeForm({'device_code': 'dc', 'user_code': 'ABC-DEF',
                         'verification_url': 'https://www.google.com/device',
                         'expires_in': 1800, 'interval': 5})
        manager = OAuthManager(self.store, client_id='new', client_secret='', post_form=form)
        self.assertTrue(manager.is_configured())
        manager.start_device_flow()
        self.assertEqual(form.calls[0][1], {'client_id': 'new', 'scope': oauth.SCOPE})

    def test_sign_out_keeps_client_and_drops_tokens(self):
        self.signed_in()
        manager = OAuthManager(self.store)
        self.assertTrue(manager.is_signed_in())
        manager.sign_out()
        self.assertEqual(self.store.load_oauth(), {'client_id': 'cid', 'client_secret': 'secret'})
        self.assertFalse(manager.is_signed_in())

    def test_sign_out_without_client_removes_file(self):
        self.store.save_oauth({'access_token': 'tok', 'expires_at': 1})
        OAuthManager(self.store).sign_out()
        self.assertFalse(os.path.exists(self.store.creds_path))

    def test_expired_access_token_without_refresh_is_signed_out(self):
        self.store.save_oauth({'access_token': 'tok', 'expires_at': 100})
        self.assertFalse(OAuthManager(self.store).is_signed_in(now=1000))
        self.assertTrue(OAuthManager(self.store).is_signed_in(now=10))


class DeviceFlowTests(OAuthTestCase):
    def manager(self, *replies):
        self.form = FakeForm(*replies)
        return OAuthManager(self.store, 'cid', 'secret', post_form=self.form)

    def test_start_device_flow_returns_codes(self):
        manager = self.manager({'device_code': 'dc', 'user_code': 'ABC-DEF',
                                'verification_url': 'https://www.google.com/device',
                                'expires_in': 1800, 'interval': 5})
        flow = manager.start_device_flow()
        self.assertEqual(flow, {'device_code': 'dc', 'user_code': 'ABC-DEF',
                                'verification_url': 'https://www.google.com/device',
                                'expires_in': 1800, 'interval': 5})
        self.assertEqual(self.form.calls[0][0], oauth.DEVICE_CODE_URL)

    def test_start_device_flow_error_raises(self):
        manager = self.manager({'error': 'invalid_client', 'error_description': 'Unauthorized'})
        with self.assertRaisesRegex(OAuthError, 'invalid_client'):
            manager.start_device_flow()

    def test_poll_pending_and_slow_down(self):
        manager = self.manager({'error': 'authorization_pending'}, {'error': 'slow_down'})
        self.assertEqual(manager.poll_device_token('dc'), {'status': 'pending'})
        self.assertEqual(manager.poll_device_token('dc'), {'status': 'slow_down'})
        url, fields = self.form.calls[0]
        self.assertEqual(url, oauth.TOKEN_URL)
        self.assertEqual(fields, {'client_id': 'cid', 'client_secret': 'secret', 'device_code': 'dc',
                                  'grant_type': oauth.DEVICE_GRANT})
        self.assertEqual(self.store.load_oauth(), {})

    def test_poll_denied_or_expired_raises(self):
        for error in ('access_denied', 'expired_token'):
            manager = self.manager({'error': error})
            with self.assertRaisesRegex(OAuthError, error):
                manager.poll_device_token('dc')

    def test_poll_success_persists_tokens_privately(self):
        manager = self.manager({'access_token': 'tok', 'refresh_token': 'refresh',
                                'expires_in': 3599, 'token_type': 'Bearer'})
        result = manager.poll_device_token('dc', now=1000)
        self.assertEqual(result, {'status': 'ok', 'token': {
            'access_token': 'tok', 'refresh_token': 'refresh', 'expires_at': 4599}})
        saved = self.store.load_oauth()
        self.assertEqual(saved['client_id'], 'cid')
        self.assertEqual(saved['client_secret'], 'secret')
        self.assertEqual(saved['expires_at'], 4599)
        self.assertEqual(stat.S_IMODE(os.stat(self.store.creds_path).st_mode), 0o600)
        self.assertTrue(OAuthManager(self.store).is_signed_in())

    def test_poll_reply_without_token_raises(self):
        with self.assertRaises(OAuthError):
            self.manager({'token_type': 'Bearer'}).poll_device_token('dc')


class AccessTokenTests(OAuthTestCase):
    def test_no_tokens_returns_none_without_request(self):
        form = FakeForm()
        self.assertIsNone(OAuthManager(self.store, 'cid', 'secret', post_form=form).get_access_token())
        self.assertEqual(form.calls, [])

    def test_cached_token_used_when_more_than_60s_left(self):
        self.signed_in(expires_at=1061)
        form = FakeForm()
        self.assertEqual(OAuthManager(self.store, post_form=form).get_access_token(now=1000), 'tok')
        self.assertEqual(form.calls, [])

    def test_refresh_within_60s_persists_new_token(self):
        self.signed_in(expires_at=1060)
        form = FakeForm({'access_token': 'new', 'expires_in': 3600})
        manager = OAuthManager(self.store, post_form=form)
        self.assertEqual(manager.get_access_token(now=1000), 'new')
        self.assertEqual(form.calls[0][1], {'client_id': 'cid', 'client_secret': 'secret',
                                            'refresh_token': 'refresh', 'grant_type': 'refresh_token'})
        saved = self.store.load_oauth()
        self.assertEqual((saved['access_token'], saved['refresh_token'], saved['expires_at']),
                         ('new', 'refresh', 4600))
        self.assertEqual(manager.get_access_token(now=1001), 'new')
        self.assertEqual(len(form.calls), 1)

    def test_revoked_grant_signs_out(self):
        self.signed_in(expires_at=0)
        manager = OAuthManager(self.store, post_form=FakeForm({'error': 'invalid_grant'}))
        self.assertIsNone(manager.get_access_token(now=1000))
        self.assertFalse(manager.is_signed_in())
        self.assertEqual(self.store.load_oauth(), {'client_id': 'cid', 'client_secret': 'secret'})

    def test_other_refresh_error_raises_and_keeps_tokens(self):
        self.signed_in(expires_at=0)
        manager = OAuthManager(self.store, post_form=FakeForm({'error': 'internal_failure'}))
        with self.assertRaises(OAuthError):
            manager.get_access_token(now=1000)
        self.assertEqual(self.store.load_oauth()['refresh_token'], 'refresh')


def playlist_item(video_id, title, owner='Artist - Topic', privacy='public'):
    snippet = {'title': title, 'resourceId': {'videoId': video_id},
               'thumbnails': {'default': {'url': 'https://i.ytimg.com/vi/%s/default.jpg' % video_id,
                                          'width': 120, 'height': 90},
                              'high': {'url': 'https://i.ytimg.com/vi/%s/hq.jpg' % video_id,
                                       'width': 480, 'height': 360}}}
    if owner:
        snippet['videoOwnerChannelTitle'] = owner
        snippet['videoOwnerChannelId'] = 'UCowner'
    return {'id': 'PLI' + video_id, 'snippet': snippet, 'contentDetails': {'videoId': video_id},
            'status': {'privacyStatus': privacy}}


class DataApiTests(OAuthTestCase):
    def setUp(self):
        OAuthTestCase.setUp(self)
        self.signed_in()
        self.form = FakeForm()

    def manager(self, route):
        self.api = FakeApi(route)
        return OAuthManager(self.store, post_form=self.form, get_json=self.api)

    def test_liked_songs_paginates_and_batches_durations(self):
        first = [playlist_item(vid(n), 'Song %d' % n) for n in range(50)]
        second = [playlist_item(vid(n), 'Song %d' % n) for n in range(50, 60)]
        second += [playlist_item(vid(98), 'Private video', owner=''),
                   playlist_item(vid(99), 'Hidden', privacy='private')]

        def route(url, method, body):
            params = query(url)
            if '/playlistItems?' in url:
                return {'items': second} if params.get('pageToken') == 'P2' else {
                    'items': first, 'nextPageToken': 'P2'}
            if '/videos?' in url:
                return {'items': [{'id': video_id, 'contentDetails': {'duration': 'PT3M5S'}}
                                  for video_id in params['id'].split(',')]}
            raise AssertionError(url)

        manager = self.manager(route)
        with mock.patch('time.time', return_value=0):
            tracks = manager.get_liked_songs(limit=100)
        self.assertEqual(len(tracks), 60)
        self.assertEqual(tracks[0]['artist'], 'Artist')
        self.assertEqual(tracks[0]['artist_id'], 'UCowner')
        self.assertEqual(tracks[0]['duration'], 185)
        self.assertEqual(tracks[0]['thumbnail'], 'https://i.ytimg.com/vi/%s/hq.jpg' % vid(0))
        first_url = self.api.calls[0]['url']
        self.assertTrue(first_url.startswith(
            oauth.DATA_API_BASE + 'playlistItems?part=snippet,contentDetails,status&playlistId=LM'
            '&maxResults=50'), first_url)
        self.assertEqual(self.api.calls[0]['headers'], {'Authorization': 'Bearer tok'})
        video_calls = [call for call in self.api.calls if '/videos?' in call['url']]
        self.assertEqual([len(query(call['url'])['id'].split(',')) for call in video_calls], [50, 10])
        self.assertTrue(video_calls[0]['url'].startswith(oauth.DATA_API_BASE + 'videos?part=contentDetails&id='))

    def test_limit_stops_pagination(self):
        def route(url, method, body):
            if '/playlistItems?' in url:
                return {'items': [playlist_item(vid(n), 'Song') for n in range(50)],
                        'nextPageToken': 'P2'}
            return {'items': []}

        manager = self.manager(route)
        with mock.patch('time.time', return_value=0):
            tracks = manager.get_playlist_items_data_api('PLabc', limit=5)
        self.assertEqual(len(tracks), 5)
        self.assertEqual(sum('/playlistItems?' in call['url'] for call in self.api.calls), 1)

    def test_not_signed_in_raises(self):
        self.store.clear_oauth()
        manager = self.manager(lambda url, method, body: {})
        with self.assertRaisesRegex(OAuthError, 'Not signed in'):
            manager.get_liked_songs()
        self.assertEqual(self.api.calls, [])

    def test_explicit_access_token_skips_store(self):
        self.store.clear_oauth()
        manager = self.manager(lambda url, method, body: {'items': []})
        self.assertEqual(manager.get_playlist_items_data_api('PLabc', access_token='given'), [])
        self.assertEqual(self.api.calls[0]['headers'], {'Authorization': 'Bearer given'})

    def test_create_playlist(self):
        manager = self.manager(lambda url, method, body: {'id': 'PLnew'})
        with mock.patch('time.time', return_value=0):
            self.assertEqual(manager.create_playlist('Road Trip', 'Songs', 'unlisted'), 'PLnew')
        call = self.api.calls[0]
        self.assertEqual(call['method'], 'POST')
        self.assertTrue(call['url'].startswith(oauth.DATA_API_BASE + 'playlists?part=snippet,status'))
        self.assertEqual(call['body'], {'snippet': {'title': 'Road Trip', 'description': 'Songs'},
                                        'status': {'privacyStatus': 'unlisted'}})

    def test_create_playlist_rejects_bad_input(self):
        manager = self.manager(lambda url, method, body: {'id': 'PLnew'})
        with self.assertRaises(ValueError):
            manager.create_playlist('  ')
        with self.assertRaises(ValueError):
            manager.create_playlist('Name', privacy='friends')
        self.assertEqual(self.api.calls, [])

    def test_delete_playlist(self):
        manager = self.manager(lambda url, method, body: {})
        with mock.patch('time.time', return_value=0):
            self.assertTrue(manager.delete_playlist('PLold'))
        self.assertEqual(self.api.calls[0]['method'], 'DELETE')
        self.assertEqual(query(self.api.calls[0]['url']), {'id': 'PLold'})
        failing = self.manager(lambda url, method, body: OAuthError('Not found', 404))
        with mock.patch('time.time', return_value=0):
            self.assertFalse(failing.delete_playlist('PLold'))

    def test_add_playlist_item(self):
        manager = self.manager(lambda url, method, body: {'id': 'PLIitem'})
        with mock.patch('time.time', return_value=0):
            self.assertEqual(manager.add_playlist_item('PLx', vid(1)), 'PLIitem')
        self.assertEqual(self.api.calls[0]['body'], {'snippet': {
            'playlistId': 'PLx', 'resourceId': {'kind': 'youtube#video', 'videoId': vid(1)}}})


class DefaultTransportTests(unittest.TestCase):
    """The default transports turn HTTP errors into OAuth replies or OAuthError."""

    def http_error(self, code, payload):
        return urllib.error.HTTPError(oauth.TOKEN_URL, code, 'error', {},
                                      io.BytesIO(json.dumps(payload).encode('utf-8')))

    def test_post_form_returns_device_flow_error_body(self):
        error = self.http_error(428, {'error': 'authorization_pending'})
        with mock.patch('urllib.request.urlopen', side_effect=error):
            self.assertEqual(oauth._default_post_form(oauth.TOKEN_URL, {'a': 'b'}),
                             {'error': 'authorization_pending'})

    def test_post_form_network_error_raises(self):
        with mock.patch('urllib.request.urlopen', side_effect=urllib.error.URLError('down')):
            with self.assertRaises(OAuthError):
                oauth._default_post_form(oauth.TOKEN_URL, {'a': 'b'})

    def test_get_json_http_error_raises_with_status(self):
        error = self.http_error(403, {'error': {'code': 403, 'message': 'quotaExceeded'}})
        with mock.patch('urllib.request.urlopen', side_effect=error):
            with self.assertRaisesRegex(OAuthError, 'quotaExceeded') as caught:
                oauth._default_get_json(oauth.DATA_API_BASE + 'playlists', {})
        self.assertEqual(caught.exception.status, 403)


if __name__ == '__main__':
    unittest.main()
