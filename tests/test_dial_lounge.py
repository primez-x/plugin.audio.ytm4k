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


if __name__ == '__main__':
    unittest.main()
