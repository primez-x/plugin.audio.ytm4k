"""Failure modes of the SponsorBlock client for music videos.

The client must never leak the video ID, never trust the response, and
never loop a skip: inputstream.adaptive resumes a seek at the chunk start
before the target, which can still lie inside the skipped segment.
"""
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
import urllib.error
import urllib.parse

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import sponsorblock  # noqa: E402

VIDEO_ID = 'dQw4w9WgXcQ'
PREFIX = hashlib.sha256(VIDEO_ID.encode()).hexdigest()[:4]


def segment(start, end, category='music_offtopic', uuid='u', action='skip'):
    return {'segment': [start, end], 'category': category, 'UUID': uuid, 'actionType': action}


def response(*segments, video_id=VIDEO_ID):
    return [{'videoID': 'otherVideo1', 'segments': [segment(1, 2, uuid='other')]},
            {'videoID': video_id, 'segments': list(segments)}]


class Opener(object):
    def __init__(self, data=None, error=None):
        self.data, self.error, self.urls = data, error, []

    def __call__(self, url):
        self.urls.append(url)
        if self.error:
            raise self.error
        return json.dumps(self.data).encode('utf-8')


class FetchTests(unittest.TestCase):
    def test_the_request_sends_only_the_hash_prefix(self):
        opener = Opener(response(segment(0, 12)))
        sponsorblock.fetch_segments(VIDEO_ID, opener=opener)
        url = urllib.parse.urlsplit(opener.urls[0])
        self.assertEqual(('https', 'sponsor.ajay.app', '/api/skipSegments/' + PREFIX),
                         (url.scheme, url.netloc, url.path))
        self.assertNotIn(VIDEO_ID, opener.urls[0])
        query = urllib.parse.parse_qs(url.query)
        self.assertEqual(list(sponsorblock.DEFAULT_CATEGORIES), json.loads(query['categories'][0]))
        self.assertEqual(['skip'], json.loads(query['actionTypes'][0]))

    def test_only_segments_of_the_video_are_returned(self):
        opener = Opener(response(segment(200, 210, uuid='b'), segment(0, 12.5, uuid='a')))
        result = sponsorblock.fetch_segments(VIDEO_ID, ['intro'], opener=opener)
        self.assertEqual([{'category': 'music_offtopic', 'start': 0.0, 'end': 12.5, 'uuid': 'a'},
                          {'category': 'music_offtopic', 'start': 200.0, 'end': 210.0, 'uuid': 'b'}],
                         result)

    def test_404_means_no_segments(self):
        error = urllib.error.HTTPError('u', 404, 'Not Found', {}, io.BytesIO(b''))
        self.assertEqual([], sponsorblock.fetch_segments(VIDEO_ID, opener=Opener(error=error)))

    def test_other_http_errors_reach_the_caller(self):
        error = urllib.error.HTTPError('u', 500, 'Server Error', {}, io.BytesIO(b''))
        with self.assertRaises(urllib.error.HTTPError):
            sponsorblock.fetch_segments(VIDEO_ID, opener=Opener(error=error))

    def test_no_request_without_categories_or_with_a_bad_video_id(self):
        opener = Opener(response(segment(0, 1)))
        self.assertEqual([], sponsorblock.fetch_segments(VIDEO_ID, [], opener=opener))
        for value in ('', '../x', VIDEO_ID + 'x', None):
            self.assertEqual([], sponsorblock.fetch_segments(value, opener=opener))
        self.assertEqual([], opener.urls)


class ParseTests(unittest.TestCase):
    def test_malformed_segments_are_ignored(self):
        bad = [segment(-1, 5), segment(5, 5), segment(9, 3), segment(float('nan'), 4),
               segment(1, float('nan')), segment(1, float('inf')), segment('1', '4'),
               segment(True, 4), segment(None, 4), segment(1, 10 ** 5000),
               {'segment': [1, 2, 3]}, {'segment': 'x'}, {'segment': None}, 'segment', None,
               segment(1, 4, action='mute'), segment(1, 4, action='poi')]
        good = segment(3, 4.5, category=7, uuid=['x'])
        result = sponsorblock.parse_segments(response(*(bad + [good])), VIDEO_ID)
        self.assertEqual([{'category': '', 'start': 3.0, 'end': 4.5, 'uuid': ''}], result)

    def test_malformed_responses_give_no_segments(self):
        for data in (None, {}, 'x', 42, [None, 'x', {'videoID': VIDEO_ID, 'segments': 'x'}],
                     [{'videoID': VIDEO_ID}], [{'videoID': VIDEO_ID, 'segments': {'a': 1}}]):
            with self.subTest(data=data):
                self.assertEqual([], sponsorblock.parse_segments(data, VIDEO_ID))

    def test_missing_action_type_counts_as_skip(self):
        raw = response({'segment': [0, 8], 'category': 'intro', 'UUID': 'z'})
        self.assertEqual(1, len(sponsorblock.parse_segments(raw, VIDEO_ID)))


class CategoryTests(unittest.TestCase):
    def test_defaults_enable_every_music_category(self):
        self.assertEqual(list(sponsorblock.DEFAULT_CATEGORIES), sponsorblock.categories_for({}))
        self.assertEqual(('music_offtopic', 'intro', 'outro', 'sponsor', 'selfpromo'),
                         sponsorblock.DEFAULT_CATEGORIES)

    def test_master_switch_turns_everything_off(self):
        self.assertEqual([], sponsorblock.categories_for({'sponsorblock': False}))

    def test_each_toggle_maps_to_its_categories(self):
        off = {'sponsorblock_music_offtopic': False, 'sponsorblock_intro_outro': False,
               'sponsorblock_sponsor': False}
        self.assertEqual([], sponsorblock.categories_for(off))
        for key, expected in (('sponsorblock_music_offtopic', ['music_offtopic']),
                              ('sponsorblock_intro_outro', ['intro', 'outro']),
                              ('sponsorblock_sponsor', ['sponsor', 'selfpromo'])):
            with self.subTest(key=key):
                self.assertEqual(expected, sponsorblock.categories_for(dict(off, **{key: True})))


class SkipTests(unittest.TestCase):
    def setUp(self):
        self.segments = [{'category': 'intro', 'start': 0.0, 'end': 10.0, 'uuid': 'a'},
                         {'category': 'outro', 'start': 200.0, 'end': 213.0, 'uuid': 'b'}]

    def test_a_segment_skips_once(self):
        skips = sponsorblock.SegmentSkips(self.segments)
        self.assertEqual('a', skips.check(0.5)['uuid'])
        self.assertIsNone(skips.check(1.5))

    def test_a_chunk_aligned_seek_back_into_the_segment_does_not_loop(self):
        skips = sponsorblock.SegmentSkips(self.segments)
        skips.check(1.0)
        # The seek to 10 s landed on the chunk start at 8 s, still inside.
        self.assertIsNone(skips.check(8.0))
        self.assertIsNone(skips.check(9.0))

    def test_the_segment_re_arms_after_playback_leaves_it(self):
        skips = sponsorblock.SegmentSkips(self.segments)
        skips.check(1.0)
        self.assertIsNone(skips.check(12.0))
        self.assertEqual('a', skips.check(2.0)['uuid'])

    def test_the_tail_of_a_segment_is_not_skipped(self):
        self.assertIsNone(sponsorblock.SegmentSkips(self.segments).check(9.6))

    def test_overlapping_segments_skip_to_the_furthest_end(self):
        skips = sponsorblock.SegmentSkips(self.segments + [
            {'category': 'sponsor', 'start': 5.0, 'end': 30.0, 'uuid': 'c'}])
        self.assertEqual('c', skips.check(6.0)['uuid'])

    def test_no_segments_never_skip(self):
        self.assertIsNone(sponsorblock.SegmentSkips(None).check(1.0))

    def test_steady_accepts_only_forward_playback_steps(self):
        self.assertTrue(sponsorblock.steady(10.0, 11.0))
        self.assertTrue(sponsorblock.steady(10.0, 13.0))
        for previous, position in ((10.0, 10.0), (10.0, 9.0), (10.0, 13.1), (None, 1.0), (1.0, None)):
            with self.subTest(previous=previous, position=position):
                self.assertFalse(sponsorblock.steady(previous, position))

    def test_ends_video(self):
        self.assertTrue(sponsorblock.ends_video(self.segments[1], 213.5))
        self.assertFalse(sponsorblock.ends_video(self.segments[1], 240.0))
        self.assertFalse(sponsorblock.ends_video(self.segments[1], 0))


if __name__ == '__main__':
    unittest.main()
