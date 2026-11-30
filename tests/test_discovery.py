# -*- coding: utf-8 -*-
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'resources', 'lib'))

import discovery


class DiscoveryTest(unittest.TestCase):
    def test_beacon_roundtrip_and_expiry(self):
        disc = discovery.PeerDiscovery(
            device_uuid='self-uuid',
            room_name='Living Room',
            http_port=8765,
            get_brief=lambda: ('Instant Crush', 'audio_only'),
        )
        pkt_other = discovery.encode_beacon('peer-uuid', 'Basement', 8765, 'Get Lucky', 'video_when_available')
        pkt_self = discovery.encode_beacon('self-uuid', 'Living Room', 8765)
        self.assertTrue(disc.ingest_packet(pkt_other, '192.168.0.32', now=100))
        self.assertFalse(disc.ingest_packet(pkt_self, '192.168.0.31', now=100))
        self.assertFalse(disc.ingest_packet(b'not-json', '192.168.0.99', now=100))

        rooms = disc.list_rooms(self_ip='192.168.0.31', now=110)
        self.assertEqual(len(rooms), 2)
        self.assertTrue(rooms[0]['is_self'])
        self.assertEqual(rooms[1]['name'], 'Basement')
        self.assertEqual(rooms[1]['url'], 'http://192.168.0.32:8765/')

        # Stale peer expires after PEER_TTL
        rooms_after = disc.list_rooms(self_ip='192.168.0.31', now=100 + discovery.PEER_TTL + 5)
        self.assertEqual(len(rooms_after), 1)


if __name__ == '__main__':
    unittest.main()
