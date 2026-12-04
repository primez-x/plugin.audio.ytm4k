# -*- coding: utf-8 -*-
import importlib
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))

import controller as ctrl_mod  # noqa: E402
import innertube  # noqa: E402
import oauth  # noqa: E402
import store as store_mod  # noqa: E402
import webcast  # noqa: E402
from tests.test_plugin import _install_kodi_stubs  # noqa: E402


_NETWORK_GUARD = mock.patch(
    'urllib.request.urlopen',
    side_effect=AssertionError('unexpected network access in account status tests'),
)


def setUpModule():
    _NETWORK_GUARD.start()


def tearDownModule():
    _NETWORK_GUARD.stop()


def _tv_menu_response(name='Matt', handle='@matt', premium_mode='premium'):
    items = []
    if premium_mode == 'premium':
        items.append({
            'compactLinkRenderer': {
                'icon': {'iconType': 'YOUTUBE_PREMIUM'},
                'title': {'runs': [{'text': 'Your Premium benefits'}]},
            }
        })
    elif premium_mode == 'free':
        items.append({
            'compactLinkRenderer': {
                'icon': {'iconType': 'YOUTUBE_PREMIUM'},
                'title': {'runs': [{'text': 'Get YouTube Premium'}]},
            }
        })
    return {
        'actions': [{
            'openPopupAction': {
                'popup': {
                    'multiPageMenuRenderer': {
                        'header': {
                            'activeAccountHeaderRenderer': {
                                'accountName': {'simpleText': name},
                                'channelHandle': {'simpleText': handle},
                            }
                        },
                        'sections': [{
                            'multiPageMenuSectionRenderer': {
                                'items': items,
                            }
                        }],
                    }
                }
            }
        }]
    }


class _TrackingSettings(object):
    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self.writes = []

    def get(self, key, default=''):
        val = self.data.get(key, '')
        return val if val not in (None, '') else default

    def set(self, key, value):
        val = str(value)
        self.data[key] = val
        self.writes.append((key, val))


class AccountStatusControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = store_mod.Store(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_controller(self, initial_settings=None, post_form=None, get_json=None, opener=None):
        settings = _TrackingSettings(initial_settings)
        addon, xbmc, xbmcgui, _xp, _vfs = _install_kodi_stubs(self.tmp.name, settings.data)
        cid = settings.get('oauth_client_id', '')
        mgr = oauth.OAuthManager(
            self.store,
            client_id=cid,
            client_secret='',
            post_form=post_form or (lambda url, fields: {}),
            get_json=get_json or (lambda url, headers, method='GET', body=None: {}),
        )
        client = innertube.YTMClient(
            language='en',
            region='US',
            oauth=mgr,
            opener=opener or (lambda url, data, headers, timeout: b'{}'),
        )
        ctrl = ctrl_mod.YTMController(
            store=self.store,
            oauth=mgr,
            client=client,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            get_setting=settings.get,
            set_setting=settings.set,
            home_win=xbmcgui.Window(10000),
        )
        return ctrl, settings, mgr, client

    def test_signed_out_no_credentials_summary_and_idempotent_sync(self):
        ctrl, settings, _mgr, _client = self._make_controller({'audio_codec': 'opus', 'playback_mode': 'audio_only'})
        summary = ctrl.get_auth_summary(now=1000.0)
        self.assertFalse(summary['signed_in'])
        self.assertFalse(summary['has_credentials'])
        self.assertFalse(summary['oauth_configured'])
        self.assertEqual(summary['status_label'], 'Signed out')
        self.assertIn('no OAuth client', summary['method_label'])
        self.assertIn('Opus', summary['quality_label'])
        self.assertIn('165 kbps', summary['quality_label'])

        changed_first = ctrl.sync_auth_settings(now=1000.0)
        self.assertTrue(changed_first)
        self.assertEqual(settings.data['auth_is_signed_in'], 'false')
        self.assertEqual(settings.data['auth_has_credentials'], 'false')

        # Second sync with unchanged state must perform zero setSetting writes.
        settings.writes.clear()
        changed_second = ctrl.sync_auth_settings(now=1000.0)
        self.assertFalse(changed_second)
        self.assertEqual(settings.writes, [])

    def test_secret_migrates_even_when_client_id_only_in_store(self):
        self.store.save_oauth({'client_id': 'stored-client-id-1234.apps.googleusercontent.com'})
        ctrl, settings, _mgr, _client = self._make_controller({
            'oauth_client_id': '',
            'oauth_client_secret': 'super-secret-value',
        })
        ctrl.migrate_gui_credentials()
        saved = self.store.load_oauth()
        self.assertEqual(saved['client_id'], 'stored-client-id-1234.apps.googleusercontent.com')
        self.assertEqual(saved['client_secret'], 'super-secret-value')
        # Plaintext secret must be cleared from Kodi settings.xml; Client ID synced back for visibility.
        self.assertEqual(settings.data['oauth_client_secret'], '')
        self.assertEqual(settings.data['oauth_client_id'], 'stored-client-id-1234.apps.googleusercontent.com')

        summary = ctrl.get_auth_summary(now=1000.0)
        self.assertTrue(summary['oauth_configured'])
        self.assertIn('Client ID + Secret saved', summary['method_label'])
        self.assertNotIn('super-secret-value', json.dumps(summary))

    def test_partial_credentials_report_missing_secret(self):
        ctrl, _settings, _mgr, _client = self._make_controller({
            'oauth_client_id': 'only-client-id.apps.googleusercontent.com',
        })
        ctrl.migrate_gui_credentials()
        summary = ctrl.get_auth_summary(now=1000.0)
        self.assertTrue(summary['has_credentials'])
        self.assertFalse(summary['oauth_configured'])
        self.assertIn('Secret missing', summary['method_label'])

    def test_expired_access_token_without_refresh_reports_expired(self):
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'old-tok',
            'expires_at': 500.0,
        })
        ctrl, _settings, _mgr, _client = self._make_controller()
        summary = ctrl.verify_account(now=1000.0)
        self.assertFalse(summary['signed_in'])
        self.assertEqual(summary['validity'], 'invalid')
        self.assertIn('expired', summary['status_label'].lower())

    def test_verify_account_detects_premium_and_identity(self):
        self.store.save_oauth({
            'client_id': 'cid-1234567890',
            'client_secret': 'sec-secret',
            'access_token': 'valid-tok',
            'refresh_token': 'ref-tok',
            'expires_at': 5000.0,
        })

        def fake_data_api(url, headers, method='GET', body=None):
            if '/channels?' in url:
                return {'items': [{'id': 'UC_MATT', 'snippet': {'title': 'Matt Music', 'customUrl': '@mattmusic'}}]}
            raise AssertionError('unexpected Data API url: %s' % url)

        def fake_opener(url, data, headers, timeout):
            if 'account/accounts_list' in url:
                return json.dumps(_tv_menu_response('Matt Music', '@mattmusic', premium_mode='premium')).encode('utf-8')
            raise AssertionError('unexpected InnerTube url: %s' % url)

        ctrl, settings, _mgr, _client = self._make_controller(
            {'audio_codec': 'aac', 'playback_mode': 'video_when_available', 'hdr': 'on'},
            get_json=fake_data_api,
            opener=fake_opener,
        )
        summary = ctrl.verify_account(now=1000.0)
        self.assertTrue(summary['signed_in'])
        self.assertEqual(summary['validity'], 'valid')
        self.assertEqual(summary['account_name'], 'Matt Music')
        self.assertEqual(summary['account_handle'], '@mattmusic')
        self.assertEqual(summary['premium'], 'yes')
        self.assertIn('Matt Music', summary['status_label'])
        self.assertIn('Premium detected', summary['premium_label'])
        self.assertIn('256 kbps SABR', summary['premium_label'])
        self.assertIn('AAC', summary['quality_label'])
        self.assertIn('4K60', summary['quality_label'])
        self.assertIn('HDR On', summary['quality_label'])
        self.assertEqual(settings.data['auth_is_signed_in'], 'true')
        self.assertEqual(settings.data['auth_premium'], summary['premium_label'])
        # Never leak secret values into summary or report
        report = ctrl.format_account_report(summary)
        self.assertNotIn('sec-secret', report)
        self.assertNotIn('valid-tok', report)
        self.assertNotIn('ref-tok', report)
        self.assertIn('Matt Music', report)

    def test_verify_account_does_not_false_positive_premium_on_upsell_text(self):
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'valid-tok',
            'refresh_token': 'ref-tok',
            'expires_at': 5000.0,
        })
        ctrl, _settings, _mgr, _client = self._make_controller(
            get_json=lambda url, headers, method='GET', body=None: {'items': []},
            opener=lambda url, data, headers, timeout: json.dumps(
                _tv_menu_response('Free User', '@freeuser', premium_mode='free')
            ).encode('utf-8'),
        )
        summary = ctrl.verify_account(now=1000.0)
        self.assertEqual(summary['premium'], 'no')
        self.assertIn('Standard', summary['premium_label'])
        self.assertNotIn('Premium detected', summary['premium_label'])

    def test_verify_account_retries_once_on_401_and_handles_invalid_grant(self):
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'stale-tok',
            'refresh_token': 'ref-tok',
            'expires_at': 5000.0,
        })
        calls = {'channels': 0}

        def fake_data_api(url, headers, method='GET', body=None):
            calls['channels'] += 1
            if headers['Authorization'] == 'Bearer stale-tok':
                raise oauth.OAuthError('Data API GET failed: Invalid Credentials', 401)
            return {'items': [{'id': 'UC1', 'snippet': {'title': 'Refreshed User', 'customUrl': '@refreshed'}}]}

        def fake_post_form(url, fields):
            self.assertEqual(fields['grant_type'], 'refresh_token')
            return {'access_token': 'fresh-tok', 'expires_in': 3600}

        ctrl, _settings, _mgr, _client = self._make_controller(
            post_form=fake_post_form,
            get_json=fake_data_api,
            opener=lambda url, data, headers, timeout: json.dumps(
                _tv_menu_response('Refreshed User', '@refreshed', premium_mode='unknown')
            ).encode('utf-8'),
        )
        summary = ctrl.verify_account(now=1000.0)
        self.assertEqual(calls['channels'], 2)
        self.assertEqual(summary['validity'], 'valid')
        self.assertEqual(summary['account_name'], 'Refreshed User')
        self.assertEqual(summary['premium'], 'unknown')

        # Now simulate revoked refresh token (invalid_grant) on expired token
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'expired-tok',
            'refresh_token': 'revoked-ref',
            'expires_at': 0.0,
        })
        ctrl2, settings2, _mgr2, _client2 = self._make_controller(
            post_form=lambda url, fields: {'error': 'invalid_grant'},
        )
        summary2 = ctrl2.verify_account(now=1000.0)
        self.assertFalse(summary2['signed_in'])
        self.assertEqual(summary2['validity'], 'invalid')
        self.assertEqual(settings2.data['auth_is_signed_in'], 'false')

    def test_verify_account_surfaces_disabled_data_api_as_partial(self):
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'tok',
            'refresh_token': 'ref',
            'expires_at': 5000.0,
        })

        def fake_data_api(url, headers, method='GET', body=None):
            raise oauth.OAuthError('Data API GET failed: YouTube Data API v3 has not been used', 403)

        ctrl, _settings, _mgr, _client = self._make_controller(
            get_json=fake_data_api,
            opener=lambda url, data, headers, timeout: json.dumps(
                _tv_menu_response('TV Only', '@tvonly', premium_mode='unknown')
            ).encode('utf-8'),
        )
        summary = ctrl.verify_account(now=1000.0)
        self.assertTrue(summary['signed_in'])
        self.assertEqual(summary['validity'], 'partial')
        self.assertFalse(summary['data_api_ok'])
        self.assertTrue(summary['tv_api_ok'])
        self.assertIn('Data API', summary['validity_label'])

    def test_verify_account_keeps_tokens_on_transient_network_error(self):
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'tok',
            'refresh_token': 'ref',
            'expires_at': 5000.0,
        })

        def fail_api(url, headers, method='GET', body=None):
            raise oauth.OAuthError('Network error: offline')

        def fail_opener(url, data, headers, timeout):
            raise OSError('offline')

        ctrl, _settings, mgr, _client = self._make_controller(get_json=fail_api, opener=fail_opener)
        summary = ctrl.verify_account(now=1000.0)
        self.assertTrue(mgr.is_signed_in())
        self.assertEqual(summary['validity'], 'error')
        self.assertIn('Check failed', summary['validity_label'])

    def test_clear_oauth_credentials_wipes_file_and_resets_settings(self):
        self.store.save_oauth({
            'client_id': 'cid',
            'client_secret': 'sec',
            'access_token': 'tok',
            'refresh_token': 'ref',
            'expires_at': 5000.0,
        })
        ctrl, settings, mgr, _client = self._make_controller({'oauth_client_id': 'cid'})
        ctrl.clear_oauth_credentials()
        self.assertFalse(os.path.exists(self.store.creds_path))
        self.assertFalse(mgr.is_configured())
        self.assertFalse(mgr.is_signed_in())
        self.assertEqual(settings.data['oauth_client_id'], '')
        self.assertEqual(settings.data['auth_is_signed_in'], 'false')
        self.assertEqual(settings.data['auth_has_credentials'], 'false')

    def test_verify_builtin_tv_uses_accounts_list_and_premium_probe(self):
        self.store.save_oauth({
            'access_token': 'tv-tok',
            'refresh_token': 'tv-ref',
            'expires_at': 5000.0,
        })
        seen_urls = []

        def fake_opener(url, data, headers, timeout):
            seen_urls.append(url)
            if 'account/accounts_list' in url:
                return json.dumps({
                    'contents': [{
                        'accountSectionListRenderer': {
                            'contents': [{
                                'accountItemSectionRenderer': {
                                    'contents': [{
                                        'accountItemRenderer': {
                                            'accountName': {'simpleText': 'Matt P'},
                                            'accountByline': {'simpleText': 'private-email@example.com'},
                                            'channelHandle': {'simpleText': '@mattp'},
                                            'isSelected': True,
                                        }
                                    }]
                                }
                            }]
                        }
                    }]
                }).encode('utf-8')
            if 'youtubei/v1/player' in url:
                return json.dumps({
                    'playabilityStatus': {'status': 'OK'},
                    'streamingData': {
                        'adaptiveFormats': [
                            {'itag': 251, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 165000},
                            {'itag': 774, 'mimeType': 'audio/webm; codecs="opus"', 'bitrate': 309000},
                        ],
                    },
                }).encode('utf-8')
            raise AssertionError('unexpected InnerTube url: %s' % url)

        settings = _TrackingSettings({'audio_codec': 'opus', 'playback_mode': 'audio_only'})
        addon, xbmc, xbmcgui, _xp, _vfs = _install_kodi_stubs(self.tmp.name, settings.data)
        mgr = oauth.OAuthManager(self.store, allow_builtin=True)
        client = innertube.YTMClient(language='en', region='US', oauth=mgr, opener=fake_opener)
        ctrl = ctrl_mod.YTMController(
            store=self.store,
            oauth=mgr,
            client=client,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            get_setting=settings.get,
            set_setting=settings.set,
            home_win=xbmcgui.Window(10000),
        )
        summary = ctrl.verify_account(now=1000.0)
        self.assertTrue(any('account/accounts_list' in u for u in seen_urls))
        self.assertTrue(any('youtubei/v1/player' in u for u in seen_urls))
        self.assertEqual(summary['validity'], 'valid')
        self.assertEqual(summary['account_name'], 'Matt P')
        self.assertEqual(summary['account_handle'], '@mattp')
        self.assertEqual(summary['premium'], 'yes')
        self.assertIn('Premium detected', summary['premium_label'])
        self.assertIn('256 kbps', summary['quality_label'])
        self.assertNotIn('private-email@example.com', json.dumps(summary))
        self.assertNotIn('private-email@example.com', ctrl.format_account_report(summary))


class PluginAuthRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _make_plugin(self, settings=None, oauth_data=None, confirm_yesno=True):
        addon, xbmc, xbmcgui, xbmcplugin, xbmcvfs = _install_kodi_stubs(self.tmp.name, settings)
        xbmcgui.Dialog.notifications = []
        xbmcgui.Dialog.texts = []
        xbmcgui.Dialog.yesno = lambda _self, *args: confirm_yesno
        store = store_mod.Store(self.tmp.name)
        if oauth_data:
            store.save_oauth(oauth_data)
        mgr = oauth.OAuthManager(
            store,
            client_id=(settings or {}).get('oauth_client_id', ''),
            post_form=lambda url, fields: {},
            get_json=lambda url, headers, method='GET', body=None: {'items': []},
        )
        client = innertube.YTMClient(
            oauth=mgr,
            opener=lambda url, data, headers, timeout: json.dumps(
                _tv_menu_response('Alex', '@alex', premium_mode='premium')
            ).encode('utf-8'),
        )
        sys.modules.pop('plugin', None)
        plugin_mod = importlib.import_module('plugin')
        plug = plugin_mod.YTMPlugin(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=xbmcvfs,
            store=store,
            oauth=mgr,
            client=client,
            home_win=xbmcgui.Window(10000),
        )
        return plug, xbmcgui, xbmcplugin, addon

    def test_auth_status_and_guide_routes_open_textviewer(self):
        plug, xbmcgui, _xp, addon = self._make_plugin(
            oauth_data={
                'client_id': 'cid',
                'client_secret': 'sec',
                'access_token': 'tok',
                'refresh_token': 'ref',
                'expires_at': 9999999999.0,
            }
        )
        plug.dispatch('plugin://plugin.audio.ytm4k/auth/status', 1)
        self.assertEqual(len(xbmcgui.Dialog.texts), 1)
        title, body = xbmcgui.Dialog.texts[0]
        self.assertIn('Account', title)
        self.assertIn('Alex', body)
        self.assertIn('Premium', body)
        self.assertEqual(addon.getSetting('auth_is_signed_in'), 'true')

        xbmcgui.Dialog.texts.clear()
        plug.dispatch('plugin://plugin.audio.ytm4k/auth/guide', 1)
        self.assertEqual(len(xbmcgui.Dialog.texts), 1)
        _gt, gbody = xbmcgui.Dialog.texts[0]
        self.assertIn('Signed-Out', gbody)
        self.assertIn('Google TV OAuth', gbody)
        self.assertIn('Premium', gbody)

    def test_root_menu_shows_account_status_row_when_signed_in(self):
        plug, _gui, xp, _addon = self._make_plugin(
            oauth_data={
                'client_id': 'cid',
                'client_secret': 'sec',
                'access_token': 'tok',
                'refresh_token': 'ref',
                'expires_at': 9999999999.0,
            }
        )
        plug.store.set_kv('auth_profile', {'status': 'valid', 'account_name': 'Alex', 'premium': 'yes'})
        plug.dispatch('plugin://plugin.audio.ytm4k/', 1)
        urls = [u for u, _li, _f in xp.entries]
        labels = [li.label for _u, li, _f in xp.entries]
        self.assertIn('plugin://plugin.audio.ytm4k/auth/status', urls)
        self.assertTrue(any('Alex' in lbl for lbl in labels), labels)

    def test_clear_credentials_honors_confirmation(self):
        oauth_data = {'client_id': 'cid', 'client_secret': 'sec'}
        plug_cancel, _gui, _xp, _addon = self._make_plugin(oauth_data=oauth_data, confirm_yesno=False)
        plug_cancel.dispatch('plugin://plugin.audio.ytm4k/auth/clear_credentials', 1)
        self.assertTrue(plug_cancel.oauth.is_configured())

        plug_ok, _gui2, _xp2, _addon2 = self._make_plugin(oauth_data=oauth_data, confirm_yesno=True)
        plug_ok.dispatch('plugin://plugin.audio.ytm4k/auth/clear_credentials', 1)
        self.assertFalse(plug_ok.oauth.is_configured())


class WebCastAuthEndpointsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = store_mod.Store(self.tmp.name)
        self.store.set_kv('setup_pin', 'pin-999')
        self.store.save_oauth({
            'client_id': 'cid-webcast-test',
            'client_secret': 'top-secret-never-leak',
            'access_token': 'tok-never-leak',
            'refresh_token': 'ref-never-leak',
            'expires_at': 9999999999.0,
        })
        settings = _TrackingSettings({'oauth_client_id': 'cid-webcast-test'})
        _addon, xbmc, xbmcgui, _xp, _vfs = _install_kodi_stubs(self.tmp.name, settings.data)
        mgr = oauth.OAuthManager(
            self.store,
            client_id='cid-webcast-test',
            get_json=lambda url, headers, method='GET', body=None: {'items': []},
        )
        client = innertube.YTMClient(
            oauth=mgr,
            opener=lambda url, data, headers, timeout: json.dumps(
                _tv_menu_response('Web User', '@webuser', premium_mode='premium')
            ).encode('utf-8'),
        )
        self.ctrl = ctrl_mod.YTMController(
            store=self.store,
            oauth=mgr,
            client=client,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            get_setting=settings.get,
            set_setting=settings.set,
            home_win=xbmcgui.Window(10000),
        )
        web_dir = os.path.join(ROOT, 'resources', 'web')
        self.srv = webcast.WebCastServer(
            self.ctrl,
            web_dir=web_dir,
            bind_address='127.0.0.1',
            port=0,
            device_uuid='u-auth',
            room_name='Living Room',
        )
        self.base = 'http://127.0.0.1:%d' % self.srv.port

    def tearDown(self):
        self.srv.close()
        self.tmp.cleanup()

    def test_verify_and_clear_require_pin_and_never_leak_secrets(self):
        _NETWORK_GUARD.stop()
        try:
            # Verify without PIN -> 403
            req_no_pin = urllib.request.Request(
                self.base + '/api/setup/oauth/verify',
                data=b'{}',
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_no_pin)
            self.assertEqual(ctx.exception.code, 403)

            # Verify with PIN -> 200, contains account info, no secrets
            req_pin = urllib.request.Request(
                self.base + '/api/setup/oauth/verify',
                data=b'{}',
                headers={'Content-Type': 'application/json', 'X-YTM4K-Pin': 'pin-999'},
                method='POST',
            )
            with urllib.request.urlopen(req_pin) as resp:
                raw = resp.read().decode('utf-8')
                body = json.loads(raw)
                self.assertEqual(body['account_name'], 'Web User')
                self.assertEqual(body['premium'], 'yes')
                self.assertNotIn('top-secret-never-leak', raw)
                self.assertNotIn('tok-never-leak', raw)
                self.assertNotIn('ref-never-leak', raw)

            # Clear with PIN -> removes credentials
            req_clear = urllib.request.Request(
                self.base + '/api/setup/oauth/clear',
                data=b'{}',
                headers={'Content-Type': 'application/json', 'X-YTM4K-Pin': 'pin-999'},
                method='POST',
            )
            with urllib.request.urlopen(req_clear) as resp:
                body = json.loads(resp.read().decode('utf-8'))
                self.assertFalse(body['oauth_configured'])
                self.assertFalse(body['signed_in'])
        finally:
            _NETWORK_GUARD.start()

    def test_auth_and_setup_serve_minimal_page_without_dashboard(self):
        _NETWORK_GUARD.stop()
        try:
            for route in ('/auth', '/setup'):
                with urllib.request.urlopen(self.base + route) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode('utf-8')
                    self.assertIn('Sign in to YouTube Music', html)
                    self.assertNotIn('tab-home', html)
                    self.assertNotIn('now-bar', html)
                head_req = urllib.request.Request(self.base + route, method='HEAD')
                with urllib.request.urlopen(head_req) as resp:
                    self.assertEqual(resp.status, 200)
        finally:
            _NETWORK_GUARD.start()


class StreamlinedTvQrSignInTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _build_env(self, oauth_data=None, post_form=None):
        addon, xbmc, xbmcgui, xbmcplugin, xbmcvfs = _install_kodi_stubs(self.tmp.name, {})
        xbmcgui.Dialog.notifications = []
        xbmcgui.Dialog.texts = []
        refreshed = []
        xbmc.executebuiltin = lambda cmd: refreshed.append(cmd)
        opened_dialogs = []

        class _FakeControl(object):
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                self.text = args[4] if len(args) > 4 else ''

            def setLabel(self, text):
                self.text = text

        class _FakeWindowDialog(object):
            def __init__(self):
                self.controls = []
                self.closed = False
                self._close_event = None
                opened_dialogs.append(self)

            def addControl(self, ctrl):
                self.controls.append(ctrl)

            def setFocus(self, _ctrl):
                pass

            def close(self):
                self.closed = True

            def doModal(self):
                # Give background poll thread up to 2s to auto-close the dialog
                import time as _t
                deadline = _t.time() + 2.0
                while not self.closed and _t.time() < deadline:
                    _t.sleep(0.01)

        xbmcgui.WindowDialog = _FakeWindowDialog
        xbmcgui.ControlLabel = _FakeControl
        xbmcgui.ControlImage = _FakeControl
        xbmcgui.ControlButton = _FakeControl

        store = store_mod.Store(self.tmp.name)
        if oauth_data:
            store.save_oauth(oauth_data)
        mgr = oauth.OAuthManager(
            store,
            post_form=post_form or (lambda url, fields: {}),
            get_json=lambda url, headers, method='GET', body=None: {'items': []},
        )
        client = innertube.YTMClient(
            oauth=mgr,
            opener=lambda url, data, headers, timeout: json.dumps(
                _tv_menu_response('Matt', '@matt', premium_mode='premium')
            ).encode('utf-8'),
        )
        sys.modules.pop('plugin', None)
        plugin_mod = importlib.import_module('plugin')
        plug = plugin_mod.YTMPlugin(
            addon=addon,
            xbmc_mod=xbmc,
            xbmcgui_mod=xbmcgui,
            xbmcplugin_mod=xbmcplugin,
            xbmcvfs_mod=xbmcvfs,
            store=store,
            oauth=mgr,
            client=client,
            home_win=xbmcgui.Window(10000),
        )
        return plug, xbmcgui, opened_dialogs, refreshed, addon

    def test_configured_auth_start_shows_google_qr_and_auto_closes_on_approval(self):
        replies = [
            {
                'device_code': 'dc-1',
                'user_code': 'WXYZ-1234',
                'verification_url': 'https://www.google.com/device',
                'expires_in': 300,
                'interval': 1,
            },
            {'error': 'authorization_pending'},
            {'access_token': 'tok-new', 'refresh_token': 'ref-new', 'expires_in': 3600, 'token_type': 'Bearer'},
        ]

        def fake_post(url, fields):
            return replies.pop(0)

        plug, xbmcgui, dialogs, refreshed, addon = self._build_env(
            oauth_data={'client_id': 'cid', 'client_secret': 'sec'},
            post_form=fake_post,
        )
        # Speed up polling wait inside test
        plug._auth_poll_step = 0.01
        plug.dispatch('plugin://plugin.audio.ytm4k/auth/start', 1)

        self.assertEqual(len(dialogs), 1)
        self.assertTrue(dialogs[0].closed)
        all_text = ' '.join(str(c.text) for c in dialogs[0].controls)
        self.assertIn('WXYZ-1234', all_text)
        self.assertIn('google.com/device', all_text)
        self.assertTrue(plug.oauth.is_signed_in())
        self.assertEqual(addon.getSetting('auth_is_signed_in'), 'true')
        self.assertIn('Container.Refresh', refreshed)
        self.assertTrue(any('Matt' in str(n[1]) for n in xbmcgui.Dialog.notifications))

    def test_unconfigured_auth_start_points_to_auth_page_and_auto_closes_when_phone_completes(self):
        plug, xbmcgui, dialogs, refreshed, addon = self._build_env(oauth_data=None)
        plug._auth_poll_step = 0.01

        import threading

        def simulate_phone_signin():
            import time as _t
            _t.sleep(0.05)
            plug.store.save_oauth({
                'client_id': 'cid-phone',
                'client_secret': 'sec-phone',
                'access_token': 'tok-phone',
                'refresh_token': 'ref-phone',
                'expires_at': 9999999999.0,
            })

        t = threading.Thread(target=simulate_phone_signin, daemon=True)
        t.start()
        plug.dispatch('plugin://plugin.audio.ytm4k/auth/start', 1)
        t.join(timeout=2.0)

        self.assertEqual(len(dialogs), 1)
        self.assertTrue(dialogs[0].closed)
        all_text = ' '.join(str(c.text) for c in dialogs[0].controls)
        self.assertIn('/auth?pin=', all_text)
        self.assertNotIn('/setup?pin=', all_text)
        self.assertTrue(plug.oauth.is_signed_in())
        self.assertEqual(addon.getSetting('auth_is_signed_in'), 'true')
        self.assertIn('Container.Refresh', refreshed)


if __name__ == '__main__':
    unittest.main()
