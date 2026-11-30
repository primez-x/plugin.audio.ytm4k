# -*- coding: utf-8 -*-
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'resources', 'lib'))

import routes


class RoutesTest(unittest.TestCase):
    def test_build_and_parse_roundtrip(self):
        url = routes.build_url('plugin://plugin.audio.ytm4k/', 'album/MPREb_123', play=1, empty='')
        self.assertEqual(url, 'plugin://plugin.audio.ytm4k/album/MPREb_123?play=1')
        segs, params = routes.parse_route(url)
        self.assertEqual(segs, ('album', 'MPREb_123'))
        self.assertEqual(params, {'play': '1'})

    def test_parse_kodi_split_argv(self):
        segs, params = routes.parse_route('plugin://plugin.audio.ytm4k/search/', '?q=Daft+Punk&filter=songs')
        self.assertEqual(segs, ('search',))
        self.assertEqual(params, {'q': 'Daft Punk', 'filter': 'songs'})


if __name__ == '__main__':
    unittest.main()
