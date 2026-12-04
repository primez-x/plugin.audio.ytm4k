# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile
import unittest
from xml.etree import ElementTree

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'resources', 'lib'))

import dial
import lounge
import store


class DialAndLoungeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = store.Store(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_dial_xml_escaping_and_msearch_match(self):
        dd = dial.device_description_xml('Living <Room> & TV', 'uuid-1234', 'http://192.168.0.31:8765/')
        root = ElementTree.fromstring(dd)
        self.assertTrue(root.tag.endswith('root'))
        idle = dial.youtube_app_xml()
        self.assertIn('<state>stopped</state>', idle)
        self.assertNotIn('<link', idle)
        app = dial.youtube_app_xml(state='running')
        self.assertIn('<state>running</state>', app)
        self.assertIn('<link rel="run" href="run"/>', app)
        self.assertNotIn('additionalData', app)
        launched = dial.youtube_app_xml(state='running', screen_id='screen-abc')
        self.assertIn('<screenId>screen-abc</screenId>', launched)
        self.assertNotIn('screenId', dial.youtube_app_xml(state='stopped', screen_id='screen-abc'))
        self.assertTrue(dial.is_dial_msearch(
            b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nST: urn:dial-multiscreen-org:service:dial:1\r\n\r\n'
        ))
        self.assertFalse(dial.is_dial_msearch(b'NOTIFY * HTTP/1.1\r\nST: ssdp:all\r\n\r\n'))
        parsed = dial.parse_launch_payload(b'pairingCode=123456789012&v=khnokW3Mw24&list=PL123')
        self.assertEqual(parsed['pairing_code'], '123456789012')
        self.assertEqual(parsed['video_id'], 'khnokW3Mw24')

    def test_lounge_chunk_parser_and_command_dispatch(self):
        body = (
            '41\n'
            '[[0,["c","SID_TEST_1","",8]],[1,["S","GS_9"]]]\n'
            '58\n'
            '[[2,["setPlaylist",{"videoId":"khnokW3Mw24","listId":"RD1"}]]]\n'
        )
        events = lounge.parse_bind_chunks(body)
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0][1], 'c')
        self.assertEqual(events[1][1], 'S')
        self.assertEqual(events[2][1], 'setPlaylist')
        self.assertEqual(events[2][2][0]['videoId'], 'khnokW3Mw24')

    def test_lounge_lifecycle_and_pairing_code(self):
        received = []
        calls = []

        def fake_http(url, data=None, headers=None, timeout=30):
            calls.append(url)
            if 'generate_screen_id' in url:
                return b'scr_001'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_xyz'}]}).encode('utf-8')
            if 'get_pairing_code' in url:
                return b'123456789012'
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SID1","",8]],[1,["S","GS1"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is None:
                frame = '[[2,["play",{}]],[3,["seekTo",{"newTime":"42.5"}]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            return b''

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            on_command=lambda name, payload: received.append((name, payload)),
            get_state=lambda: {'video_id': 'khnokW3Mw24', 'playing': True, 'position': 12.0, 'duration': 300.0},
            http_request=fake_http,
        )
        code = recv.get_pairing_code()
        self.assertEqual(code, '123 456 789 012')
        self.assertEqual(self.store.get_kv('lounge_screen_id'), 'scr_001')
        self.assertTrue(recv.open_session())
        self.assertEqual(recv.sid, 'SID1')
        self.assertEqual(recv.gsessionid, 'GS1')
        recv.poll_once()
        self.assertEqual([c[0] for c in received], ['play', 'seekTo'])
        self.assertEqual(received[1][1]['newTime'], '42.5')
        self.assertEqual(recv.last_aid, 3)

    def test_lounge_streaming_readline_dispatches_incrementally_and_sends_aid(self):
        import io
        received = []
        seen_urls = []

        def fake_http(url, data=None, headers=None, timeout=30):
            seen_urls.append(url)
            if 'generate_screen_id' in url:
                return b'scr_002'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_stream'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SID2","",8]],[1,["S","GS2"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            return b''

        def fake_stream(url, data=None, headers=None, timeout=30):
            seen_urls.append(url)
            f1 = '[[2,["pause",{}]]]'
            f2 = '[[3,["next",{}]]]'
            payload = ('%d\n%s\n%d\n%s\n' % (len(f1), f1, len(f2), f2)).encode('utf-8')
            return io.BytesIO(payload)

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Basement',
            on_command=lambda name, payload: received.append((name, payload)),
            http_request=fake_http,
            http_stream=fake_stream,
        )
        recv.open_session()
        recv.poll_once()
        self.assertEqual([c[0] for c in received], ['pause', 'next'])
        self.assertEqual(recv.last_aid, 3)
        self.assertTrue(any('AID=1' in u for u in seen_urls))
        self.assertTrue(any('AID=3' in u for u in seen_urls))

    def test_single_remote_set_volume_does_not_echo_or_send_now_playing(self):
        sent_posts = []
        current_vol = [80, False]
        now = [100.0]

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_vol_1'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_v1'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDV1","",8]],[1,["S","GSV1"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                return b''
            return b''

        def on_cmd(name, payload):
            if name == 'setVolume':
                current_vol[0] = max(0, min(100, int(round(float(payload['volume'])))))
                return {'volume': current_vol[0], 'muted': current_vol[1]}

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            on_command=on_cmd,
            get_state=lambda: {
                'video_id': 'khnokW3Mw24', 'playing': True, 'paused': False,
                'position': 10.0, 'duration': 200.0,
                'volume': current_vol[0], 'muted': current_vol[1],
            },
            http_request=fake_http,
            clock=lambda: now[0],
        )
        recv.open_session()
        devices = json.dumps([{'type': 'REMOTE_CONTROL', 'id': 'r1', 'name': 'iPhone'}])
        recv._handle_events([(2, 'loungeStatus', [{'devices': devices}])])
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('onVolumeChanged', sent_posts[0])
        sent_posts.clear()

        # Simulate rapid and varied-interval volume-down presses from the phone.
        for step_t, vol in ((100.0, 74), (100.2, 68), (100.65, 62), (101.0, 56)):
            now[0] = step_t
            recv._handle_events([(3, 'setVolume', [{'volume': str(vol)}])])
            # Kodi immediately emits Application.OnVolumeChanged for each change.
            recv.notify_local_volume(vol, False)
            recv.drain_pending(now=now[0])

        self.assertEqual(current_vol[0], 56)
        self.assertEqual(sent_posts, [])

        # Even after the settle window passes, no stale echo is sent back to the sole sender.
        now[0] = 105.0
        recv.drain_pending(now=now[0])
        self.assertEqual(sent_posts, [])

    def test_lagging_kodi_volume_notification_does_not_echo_stale_level(self):
        sent_posts = []
        current_vol = [50, False]
        now = [150.0]

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_lag'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_lag'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDLAG","",8]],[1,["S","GSLAG"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                return b''
            return b''

        def on_cmd(name, payload):
            if name == 'setVolume':
                current_vol[0] = int(round(float(payload['volume'])))
                return {'volume': current_vol[0], 'muted': current_vol[1]}

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            on_command=on_cmd,
            get_state=lambda: {'playing': False, 'volume': current_vol[0], 'muted': current_vol[1]},
            get_volume=lambda: (current_vol[0], current_vol[1]),
            http_request=fake_http,
            clock=lambda: now[0],
        )
        recv.open_session()
        devices = json.dumps([{'type': 'REMOTE_CONTROL', 'id': 'r1', 'name': 'iPhone'}])
        recv._handle_events([(2, 'loungeStatus', [{'devices': devices}])])
        sent_posts.clear()

        # Phone drags 50 -> 55 -> 60 before Kodi delivers the lagging notification for 55.
        recv._handle_events([(3, 'setVolume', [{'volume': '55'}])])
        now[0] = 150.05
        recv._handle_events([(4, 'setVolume', [{'volume': '60'}])])
        now[0] = 150.10
        recv.notify_local_volume(55, False)
        recv.notify_local_volume(60, False)

        # After the hold window expires, live Kodi volume is 60 (matches remote), so nothing is sent.
        now[0] = 152.0
        recv.drain_pending(now=now[0])
        self.assertEqual(current_vol[0], 60)
        self.assertEqual(sent_posts, [])

    def test_tx_worker_survives_state_exception_and_poster_stops_without_retry(self):
        import threading
        sent_posts = []
        calls = [0]
        first_failed = threading.Event()
        done = threading.Event()

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_surv'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_surv'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDSURV","",8]],[1,["S","GSSURV"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                done.set()
                return b''
            return b''

        def flaky_state():
            calls[0] += 1
            if calls[0] == 1:
                first_failed.set()
                raise RuntimeError('transient Kodi error')
            return {'playing': False, 'volume': 70, 'muted': False}

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            get_state=flaky_state,
            http_request=fake_http,
        )
        recv.open_session()
        recv._start_tx_worker()
        try:
            recv.request_report()
            self.assertTrue(first_failed.wait(timeout=2.0))
            recv.request_report()
            self.assertTrue(done.wait(timeout=2.0))
            self.assertTrue(recv._tx_thread.is_alive())
            self.assertEqual(len(sent_posts), 1)
        finally:
            recv.stop()

        # _KeepAlivePoster refuses to connect once the stop event is set.
        stop_ev = threading.Event()
        stop_ev.set()
        poster = lounge._KeepAlivePoster(timeout=5, stop_event=stop_ev)
        with self.assertRaises(OSError):
            poster.post('http://127.0.0.1:1/bind', b'x=1')

    def test_multi_remote_and_delta_set_volume_coalesce_to_single_on_volume_changed(self):
        sent_posts = []
        current_vol = [80, False]
        now = [200.0]

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_vol_2'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_v2'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDV2","",8]],[1,["S","GSV2"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                return b''
            return b''

        def on_cmd(name, payload):
            if name == 'setVolume':
                if 'volume' in payload:
                    current_vol[0] = max(0, min(100, int(round(float(payload['volume'])))))
                elif 'delta' in payload:
                    current_vol[0] = max(0, min(100, current_vol[0] + int(round(float(payload['delta'])))))
                return {'volume': current_vol[0], 'muted': current_vol[1]}

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            on_command=on_cmd,
            get_state=lambda: {
                'video_id': 'khnokW3Mw24', 'playing': True, 'paused': False,
                'position': 10.0, 'duration': 200.0,
                'volume': current_vol[0], 'muted': current_vol[1],
            },
            http_request=fake_http,
            clock=lambda: now[0],
        )
        recv.open_session()
        devices = json.dumps([
            {'type': 'REMOTE_CONTROL', 'id': 'r1', 'name': 'iPhone'},
            {'type': 'REMOTE_CONTROL', 'id': 'r2', 'name': 'iPad'},
        ])
        recv._handle_events([(2, 'loungeStatus', [{'devices': devices}])])
        sent_posts.clear()

        for step_t, vol in ((200.0, 75), (200.2, 70), (200.4, 65)):
            now[0] = step_t
            recv._handle_events([(3, 'setVolume', [{'volume': str(vol)}])])
            recv.drain_pending(now=now[0])
        self.assertEqual(sent_posts, [])

        # Once the debounce window expires, send one onVolumeChanged with the final volume only.
        now[0] = 201.0
        recv.drain_pending(now=now[0])
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('onVolumeChanged', sent_posts[0])
        self.assertIn('req0_volume=65', sent_posts[0])
        self.assertNotIn('nowPlaying', sent_posts[0])
        sent_posts.clear()

        # Delta-only setVolume also coalesces to one onVolumeChanged with the resulting volume.
        now[0] = 202.0
        recv._handle_events([(4, 'setVolume', [{'delta': '-5'}])])
        now[0] = 202.1
        recv._handle_events([(5, 'setVolume', [{'delta': '-5'}])])
        recv.drain_pending(now=now[0])
        self.assertEqual(sent_posts, [])
        now[0] = 202.8
        recv.drain_pending(now=now[0])
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('req0_volume=55', sent_posts[0])

    def test_local_kodi_volume_change_debounces_and_sends_only_on_volume_changed(self):
        sent_posts = []
        current_vol = [80]
        now = [300.0]

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_vol_3'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_v3'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDV3","",8]],[1,["S","GSV3"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                return b''
            return b''

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            get_state=lambda: {'playing': False, 'volume': current_vol[0], 'muted': False},
            http_request=fake_http,
            clock=lambda: now[0],
        )
        recv.open_session()
        devices = json.dumps([{'type': 'REMOTE_CONTROL', 'id': 'r1', 'name': 'iPhone'}])
        recv._handle_events([(2, 'loungeStatus', [{'devices': devices}])])
        sent_posts.clear()

        # Simulate TV remote volume down steps.
        for step_t, vol in ((300.0, 75), (300.05, 70), (300.1, 65)):
            now[0] = step_t
            current_vol[0] = vol
            recv.notify_local_volume(vol, False)
            recv.drain_pending(now=now[0])
        self.assertEqual(sent_posts, [])

        now[0] = 300.35
        recv.drain_pending(now=now[0])
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('onVolumeChanged', sent_posts[0])
        self.assertIn('req0_volume=65', sent_posts[0])
        self.assertNotIn('nowPlaying', sent_posts[0])

    def test_periodic_report_does_not_leak_stale_volume_during_remote_adjustment(self):
        sent_posts = []
        reported_kodi_vol = [80]
        now = [400.0]

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_vol_4'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_v4'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDV4","",8]],[1,["S","GSV4"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                return b''
            return b''

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            on_command=lambda name, payload: {'volume': int(payload['volume']), 'muted': False},
            get_state=lambda: {
                'video_id': 'khnokW3Mw24', 'playing': True, 'paused': False,
                'position': 15.0, 'duration': 200.0,
                'volume': reported_kodi_vol[0], 'muted': False,
            },
            http_request=fake_http,
            clock=lambda: now[0],
        )
        recv.open_session()
        devices = json.dumps([{'type': 'REMOTE_CONTROL', 'id': 'r1', 'name': 'iPhone'}])
        recv._handle_events([(2, 'loungeStatus', [{'devices': devices}])])
        sent_posts.clear()

        # Remote adjusts volume to 70 while a stale snapshot still reads 80.
        now[0] = 400.0
        recv._handle_events([(3, 'setVolume', [{'volume': '70'}])])
        now[0] = 400.2
        recv.report_now_playing()
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('nowPlaying', sent_posts[0])
        self.assertNotIn('onVolumeChanged', sent_posts[0])

    def test_async_outbound_sender_does_not_block_receive_loop_and_serializes_ofs(self):
        import threading
        first_post_entered = threading.Event()
        release_first_post = threading.Event()
        post_order = []
        received = []
        active_posts = [0]
        max_concurrent_posts = [0]

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_async'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_async'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDA","",8]],[1,["S","GSA"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                active_posts[0] += 1
                if active_posts[0] > max_concurrent_posts[0]:
                    max_concurrent_posts[0] = active_posts[0]
                if not first_post_entered.is_set():
                    first_post_entered.set()
                    release_first_post.wait(timeout=2.0)
                post_order.append(data.decode('utf-8'))
                active_posts[0] -= 1
                return b''
            return b''

        recv = lounge.LoungeReceiver(
            self.store,
            screen_name='Living Room',
            on_command=lambda name, payload: received.append((name, payload)),
            get_state=lambda: {
                'video_id': 'khnokW3Mw24', 'playing': True, 'paused': False,
                'position': 20.0, 'duration': 200.0, 'volume': 70, 'muted': False,
            },
            http_request=fake_http,
        )
        recv.open_session()
        recv._start_tx_worker()
        try:
            # First command triggers an outbound report that blocks inside fake_http.
            recv._handle_events([(2, 'seekTo', [{'newTime': '20'}])])
            self.assertTrue(first_post_entered.wait(timeout=2.0))

            # While the first HTTP POST is still blocked, the receive loop processes
            # play + setVolume immediately without waiting on the network.
            recv._handle_events([
                (3, 'play', [{}]),
                (4, 'setVolume', [{'volume': '65'}]),
            ])
            self.assertEqual([c[0] for c in received], ['seekTo', 'play', 'setVolume'])

            release_first_post.set()
            recv._stop.set()
            with recv._tx_cond:
                recv._tx_cond.notify_all()
            recv._tx_thread.join(timeout=2.0)
            self.assertEqual(max_concurrent_posts[0], 1)
            self.assertGreaterEqual(len(post_order), 1)
        finally:
            release_first_post.set()
            recv.stop()

    def test_keep_alive_poster_reuses_connection_and_recovers_from_close(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        seen_ports = []
        close_after = [False]

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or '0')
                body = self.rfile.read(length)
                seen_ports.append(self.client_address[1])
                if close_after[0]:
                    self.close_connection = True
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(('127.0.0.1', 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        poster = lounge._KeepAlivePoster(timeout=5)
        url = 'http://127.0.0.1:%d/bind?SID=1' % srv.server_address[1]
        try:
            self.assertEqual(poster.post(url, b'a=1'), b'a=1')
            self.assertEqual(poster.post(url, b'b=2'), b'b=2')
            # Both requests reused the same TCP client port.
            self.assertEqual(len(seen_ports), 2)
            self.assertEqual(seen_ports[0], seen_ports[1])

            # Server closes the idle socket after this response; next POST reconnects cleanly.
            close_after[0] = True
            self.assertEqual(poster.post(url, b'c=3'), b'c=3')
            close_after[0] = False
            self.assertEqual(poster.post(url, b'd=4'), b'd=4')
            self.assertEqual(len(seen_ports), 4)
            self.assertNotEqual(seen_ports[2], seen_ports[3])
        finally:
            poster.close()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_remote_connected_resyncs_already_listed_sender_and_stale_list_id_clears(self):
        sent_posts = []
        now = [500.0]
        kodi_state = {
            'video_id': '90bn6IuaNdc',
            'playing': True,
            'paused': False,
            'position': 12.0,
            'duration': 155.0,
            'queue_index': 0,
            'has_previous': False,
            'has_next': True,
            'volume': 75,
            'muted': False,
        }

        def fake_http(url, data=None, headers=None, timeout=30):
            if 'generate_screen_id' in url:
                return b'scr_sync'
            if 'get_lounge_token_batch' in url:
                return json.dumps({'screens': [{'loungeToken': 'tok_sync'}]}).encode('utf-8')
            if 'bc/bind' in url and data is not None and b'count=0' in data:
                frame = '[[0,["c","SIDSYNC","",8]],[1,["S","GSSYNC"]]]'
                return ('%d\n%s\n' % (len(frame), frame)).encode('utf-8')
            if 'bc/bind' in url and data is not None:
                sent_posts.append(data.decode('utf-8'))
                return b''
            return b''

        recv = lounge.LoungeReceiver(
            self.store,
            theme='m',
            screen_name='Kodi-Basement',
            get_state=lambda: dict(kodi_state),
            http_request=fake_http,
            clock=lambda: now[0],
        )
        recv.open_session()
        devices = json.dumps([{'type': 'REMOTE_CONTROL', 'id': 'r1', 'name': 'iPhone'}])
        recv._handle_events([(2, 'loungeStatus', [{'devices': devices}])])
        sent_posts.clear()

        # Remote casts a 2-track playlist.
        recv._handle_events([(3, 'setPlaylist', [{
            'videoId': '90bn6IuaNdc',
            'videoIds': '90bn6IuaNdc,TU2kznN8diY',
            'listId': 'RD_CAST_1',
            'currentIndex': '0',
        }])])
        self.assertTrue(any('req0_listId=RD_CAST_1' in p for p in sent_posts))
        sent_posts.clear()

        # Track 2 in the same cast playlist keeps listId and updates videoId + currentIndex.
        kodi_state.update({'video_id': 'TU2kznN8diY', 'queue_index': 1, 'position': 5.0})
        recv.report_now_playing()
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('req0_videoId=TU2kznN8diY', sent_posts[0])
        self.assertIn('req0_listId=RD_CAST_1', sent_posts[0])
        self.assertIn('req0_currentIndex=1', sent_posts[0])
        sent_posts.clear()

        # Kodi switches to a track outside the cast playlist: listId must not stay stale.
        kodi_state.update({'video_id': 'qz0W4XPCiQs', 'queue_index': 9, 'position': 42.0})
        recv.report_now_playing()
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('req0_videoId=qz0W4XPCiQs', sent_posts[0])
        self.assertNotIn('listId=RD_CAST_1', sent_posts[0])
        sent_posts.clear()

        # Phone wakes and emits remoteConnected while still in loungeStatus senders: must push full state!
        recv._handle_events([(4, 'remoteConnected', [{'id': 'r1', 'name': 'iPhone'}])])
        self.assertEqual(len(sent_posts), 1)
        self.assertIn('req0_videoId=qz0W4XPCiQs', sent_posts[0])
        self.assertIn('onHasPreviousNextChanged', sent_posts[0])
        self.assertIn('onVolumeChanged', sent_posts[0])

        # remoteDisconnected removes sender cleanly.
        recv._handle_events([(5, 'remoteDisconnected', [{'id': 'r1', 'name': 'iPhone'}])])
        self.assertFalse(recv.has_senders)


if __name__ == '__main__':
    unittest.main()
