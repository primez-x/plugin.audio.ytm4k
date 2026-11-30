# -*- coding: utf-8 -*-
import json
import os
import sys
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'resources', 'lib'))

import discovery
import webcast


class _FakeManifestStore(object):
    def read(self, name):
        if name == 'dash-khnokW3Mw24.mpd':
            return b'<MPD/>'
        return None


class _FakeController(object):
    def __init__(self):
        self.mode = 'audio_only'
        self.played = []
        self.liked = False

    def get_status(self):
        return {
            'room_name': 'Living Room',
            'playing': bool(self.played),
            'paused': False,
            'video_id': self.played[-1] if self.played else '',
            'title': 'Instant Crush' if self.played else '',
            'artist': 'Daft Punk' if self.played else '',
            'playback_mode': self.mode,
            'signed_in': False,
            'liked': self.liked,
        }

    def get_home(self):
        return {'quick_picks': [], 'listen_again': [], 'charts': []}

    def search(self, q, filt=None):
        return {'tracks': [], 'query': q, 'filter': filt}

    def get_library(self):
        return {'liked_songs': [], 'playlists': [], 'favorites': [], 'history': []}

    def get_charts(self):
        return {'songs': []}

    def get_queue(self):
        return []

    def play_video_id(self, vid):
        self.played.append(vid)
        return {'ok': True, 'video_id': vid}

    def play_playlist(self, pid):
        return {'ok': True, 'playlist_id': pid}

    def play_request(self, data):
        vid = (data.get('track') or {}).get('video_id') or data.get('video_id') or ''
        self.played.append(vid)
        return {'ok': True, 'video_id': vid}

    def toggle_playback_mode(self, reopen=True):
        self.mode = 'video_when_available' if self.mode == 'audio_only' else 'audio_only'
        return {'playback_mode': self.mode}

    def set_playback_mode(self, mode, reopen=True):
        self.mode = mode
        return {'playback_mode': self.mode}

    def toggle_like(self, data):
        self.liked = not self.liked
        return {'liked': self.liked}

    def transport(self, data):
        return {'ok': True, 'action': data.get('action')}

    def verify_setup_pin(self, pin):
        return pin == 'secret-pin-42'

    def poll_oauth_device_flow(self, device_code):
        return {'status': 'ok'}

    def get_setup_status(self):
        return {'room_name': 'Living Room', 'playback_mode': self.mode, 'signed_in': False, 'oauth_configured': False}


class WebCastTest(unittest.TestCase):
    def setUp(self):
        self.ctrl = _FakeController()
        self.disc = discovery.PeerDiscovery('u1', 'Living Room', 8765)
        web_dir = os.path.join(os.path.dirname(__file__), '..', 'resources', 'web')
        self.srv = webcast.WebCastServer(
            self.ctrl,
            web_dir=web_dir,
            manifest_store=_FakeManifestStore(),
            discovery=self.disc,
            bind_address='127.0.0.1',
            port=0,
            device_uuid='u1',
            room_name='Living Room',
        )
        self.base = 'http://127.0.0.1:%d' % self.srv.port

    def tearDown(self):
        self.srv.close()

    def test_index_dial_dash_and_api_flows(self):
        with urllib.request.urlopen(self.base + '/') as r:
            self.assertEqual(r.status, 200)
            self.assertIn(b'YTM4K Web-Cast', r.read())

        with urllib.request.urlopen(self.base + '/dial/dd.xml') as r:
            self.assertEqual(r.status, 200)
            self.assertIn('/dial/apps/', r.headers.get('Application-URL', ''))
            self.assertIn(b'Living Room', r.read())

        with urllib.request.urlopen(self.base + '/dash/dash-khnokW3Mw24.mpd') as r:
            self.assertEqual(r.read(), b'<MPD/>')

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.base + '/dash/../etc/passwd')
        self.assertEqual(ctx.exception.code, 404)

        req = urllib.request.Request(
            self.base + '/api/cast_url',
            data=json.dumps({'url': 'https://music.youtube.com/watch?v=khnokW3Mw24'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req) as r:
            res = json.loads(r.read().decode('utf-8'))
            self.assertEqual(res['video_id'], 'khnokW3Mw24')

        req_mode = urllib.request.Request(
            self.base + '/api/mode',
            data=json.dumps({'mode': 'toggle'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req_mode) as r:
            self.assertEqual(json.loads(r.read().decode('utf-8'))['playback_mode'], 'video_when_available')

    def test_security_csrf_host_pin_smuggling_and_clean_close(self):
        import socket as sock_mod

        # 1. Non-JSON Content-Type CSRF simple request rejected with 415
        req_plain = urllib.request.Request(
            self.base + '/api/transport',
            data=b'{"action":"stop"}',
            headers={'Content-Type': 'text/plain'},
            method='POST',
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_plain)
        self.assertEqual(ctx.exception.code, 415)

        # 2. Cross-origin POST rejected with 403
        req_xorig = urllib.request.Request(
            self.base + '/api/transport',
            data=b'{"action":"stop"}',
            headers={'Content-Type': 'application/json', 'Origin': 'http://evil.example'},
            method='POST',
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_xorig)
        self.assertEqual(ctx.exception.code, 403)

        # 3. DNS rebinding / foreign Host header rejected with 403
        req_host = urllib.request.Request(self.base + '/api/status', headers={'Host': 'evil.example:8765'})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_host)
        self.assertEqual(ctx.exception.code, 403)

        # 4. /api/setup/* requires valid Setup PIN and never returns tokens
        req_nopin = urllib.request.Request(
            self.base + '/api/setup/oauth/poll',
            data=b'{"device_code":"dc1"}',
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_nopin)
        self.assertEqual(ctx.exception.code, 403)

        req_pin = urllib.request.Request(
            self.base + '/api/setup/oauth/poll',
            data=b'{"device_code":"dc1"}',
            headers={'Content-Type': 'application/json', 'X-YTM4K-Pin': 'secret-pin-42'},
            method='POST',
        )
        with urllib.request.urlopen(req_pin) as r:
            body = json.loads(r.read().decode('utf-8'))
            self.assertEqual(body, {'status': 'ok'})
            self.assertNotIn('token', body)

        # 5. Oversized POST closes connection so smuggled second request never runs
        s = sock_mod.create_connection(('127.0.0.1', self.srv.port), timeout=5)
        try:
            smuggle = (
                'POST /api/play HTTP/1.1\r\n'
                'Host: 127.0.0.1:%d\r\n'
                'Content-Type: application/json\r\n'
                'Content-Length: 999999\r\n\r\n'
                'POST /api/cast_url HTTP/1.1\r\n'
                'Host: 127.0.0.1:%d\r\n'
                'Content-Type: application/json\r\n'
                'Content-Length: 29\r\n\r\n'
                '{"url":"khnokW3Mw24"}'
            ) % (self.srv.port, self.srv.port)
            s.sendall(smuggle.encode('ascii'))
            chunks = []
            while True:
                part = s.recv(4096)
                if not part:
                    break
                chunks.append(part)
            full_resp = b''.join(chunks)
            self.assertIn(b'413', full_resp)
            self.assertEqual(full_resp.count(b'HTTP/1.1'), 1)
            self.assertEqual(self.ctrl.played, [])
        finally:
            s.close()

        # 6. Idle keep-alive client socket does not keep worker threads alive after close()
        idle = sock_mod.create_connection(('127.0.0.1', self.srv.port), timeout=5)
        try:
            idle.sendall(('GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: keep-alive\r\n\r\n' % self.srv.port).encode('ascii'))
            self.assertIn(b'200 OK', idle.recv(4096))
            self.srv.close()
            self.assertEqual(len(self.srv._worker_threads), 0)
        finally:
            idle.close()


if __name__ == '__main__':
    unittest.main()
