"""Failure modes of the DASH manifest built from YouTube adaptive formats.

inputstream.adaptive seeks a WebM stream only to the start of a chunk, but
an MP4 stream to the exact sample, and the first video stream sets the time
every later stream seeks to. A manifest with WebM audio, or with audio
before video, starts audio seconds before video after every seek. The
CoreELEC S922X has no AV1 decoder (av1_unsupport) and no 8K VP9 decoder.
"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import dash  # noqa: E402

NS = {'d': 'urn:mpeg:dash:schema:mpd:2011'}
URL = 'https://rr2.googlevideo.com/videoplayback?id=1&itag=%d&expire=9&sig=a%%3Db'
VIDEO_ID = 'dQw4w9WgXcQ'


def video(itag, codecs, height, fps=30, hdr=False, container='webm', **extra):
    fmt = {
        'itag': itag, 'url': URL % itag,
        'mimeType': 'video/%s; codecs="%s"' % (container, codecs),
        'bitrate': height * 10000 + fps, 'width': height * 16 // 9, 'height': height, 'fps': fps,
        'initRange': {'start': '0', 'end': '219'}, 'indexRange': {'start': '220', 'end': '1999'},
        'approxDurationMs': '213776',
        'colorInfo': {'transferCharacteristics': 'COLOR_TRANSFER_CHARACTERISTICS_SMPTEST2084'
                      if hdr else 'COLOR_TRANSFER_CHARACTERISTICS_BT709'},
    }
    fmt.update(extra)
    return fmt


def audio(itag, codecs='mp4a.40.2', container='mp4', bitrate=130000, track=None, **extra):
    fmt = {
        'itag': itag, 'url': URL % itag,
        'mimeType': 'audio/%s; codecs="%s"' % (container, codecs), 'bitrate': bitrate,
        'audioSampleRate': '44100', 'audioChannels': 2,
        'initRange': {'start': '0', 'end': '631'}, 'indexRange': {'start': '632', 'end': '4999'},
        'approxDurationMs': '213800',
    }
    if track:
        fmt['audioTrack'] = {'id': track[0], 'displayName': track[1], 'audioIsDefault': track[2]}
    fmt.update(extra)
    return fmt


# The adaptive formats of a 4K60 HDR music video, reduced to one of each kind.
FOUR_K = [
    video(337, 'vp09.02.51.10.01.09.16.09.00', 2160, 60, hdr=True),
    video(315, 'vp09.00.51.08', 2160, 60),
    video(303, 'vp09.00.41.08', 1080, 60),
    video(244, 'vp09.00.30.08', 480, 30),
    video(701, 'av01.0.13M.10.0.110.09.16.09.0', 2160, 60, hdr=True, container='mp4'),
    video(399, 'av01.0.08M.08', 1080, 60, container='mp4'),
    video(299, 'avc1.64002a', 1080, 60, container='mp4'),
    audio(140), audio(139, 'mp4a.40.5', bitrate=49000),
    audio(251, 'opus', 'webm', 160000),
]


def parse(text):
    return ElementTree.fromstring(text)


def sets(root):
    return root.findall('d:Period/d:AdaptationSet', NS)


def itags(adaptation_set):
    return [int(rep.get('id')) for rep in adaptation_set.findall('d:Representation', NS)]


class ManifestTests(unittest.TestCase):
    def test_video_comes_before_audio(self):
        kinds = [s.get('contentType') for s in sets(parse(dash.manifest(FOUR_K)))]
        self.assertEqual(['video', 'audio'], kinds)

    def test_audio_is_the_best_mp4_aac_track_only(self):
        audio_set = sets(parse(dash.manifest(FOUR_K)))[1]
        self.assertEqual([140], itags(audio_set))
        self.assertEqual('audio/mp4', audio_set.get('mimeType'))

    def test_webm_audio_is_never_listed(self):
        text = dash.manifest(FOUR_K)
        self.assertNotIn('opus', text)
        self.assertNotIn('audio/webm', text)

    def test_drc_audio_is_not_used(self):
        formats = FOUR_K + [audio(140, bitrate=999999, isDrc=True)]
        rep = sets(parse(dash.manifest(formats)))[1].find('d:Representation', NS)
        self.assertNotEqual('999999', rep.get('bandwidth'))

    def test_vp9_sdr_is_used_without_hdr(self):
        self.assertEqual([315, 303], itags(sets(parse(dash.manifest(FOUR_K, hdr=False)))[0]))

    def test_vp9_hdr_is_used_when_the_display_supports_hdr(self):
        self.assertEqual([337], itags(sets(parse(dash.manifest(FOUR_K, hdr=True)))[0]))

    def test_hdr_falls_back_to_sdr_when_the_video_has_no_hdr(self):
        formats = [f for f in FOUR_K if f['itag'] != 337]
        self.assertEqual([315, 303], itags(sets(parse(dash.manifest(formats, hdr=True)))[0]))

    def test_one_frame_rate_per_video_set(self):
        video_set = sets(parse(dash.manifest(FOUR_K)))[0]
        self.assertEqual({'60'}, set(rep.get('frameRate') for rep in video_set.findall('d:Representation', NS)))

    def test_av1_is_never_used(self):
        self.assertNotIn('av01', dash.manifest(FOUR_K))
        self.assertNotIn('av01', dash.manifest(FOUR_K, hdr=True))
        formats = [f for f in FOUR_K if not f['mimeType'].startswith('video/webm')]
        self.assertEqual([299], itags(sets(parse(dash.manifest(formats)))[0]))

    def test_only_av1_video_gives_no_manifest(self):
        formats = [video(701, 'av01.0.13M.10', 2160, 60, container='mp4'), audio(140)]
        self.assertIsNone(dash.manifest(formats))

    def test_vp9_above_4k60_is_not_used(self):
        formats = [video(272, 'vp9', 4320, 60), video(315, 'vp09.00.51.08', 2160, 60),
                   video(999, 'vp9', 1080, 120), audio(140)]
        self.assertEqual([315], itags(sets(parse(dash.manifest(formats)))[0]))

    def test_h264_is_used_without_vp9(self):
        formats = [video(137, 'avc1.640028', 1080, container='mp4'),
                   video(136, 'avc1.4d401f', 720, container='mp4'), audio(140)]
        video_set = sets(parse(dash.manifest(formats)))[0]
        self.assertEqual(([137, 136], 'video/mp4'), (itags(video_set), video_set.get('mimeType')))

    def test_formats_without_a_url_or_byte_ranges_are_skipped(self):
        formats = [video(315, 'vp09.00.51.08', 2160, url=''),
                   video(308, 'vp09.00.50.08', 1440, indexRange=None),
                   video(303, 'vp09.00.41.08', 1080), audio(140)]
        self.assertEqual([303], itags(sets(parse(dash.manifest(formats)))[0]))

    def test_malformed_formats_are_skipped(self):
        # YouTube data is untrusted: a broken format must not stop the manifest.
        broken = [video(315, 'vp09.00.51.08', 2160, indexRange={'start': '220'}),
                  video(308, 'vp09.00.50.08', 1440, initRange={'start': 'x', 'end': '9'}),
                  dict(video(302, 'vp09.00.40.08', 720), height='720'),
                  dict(video(301, 'vp09.00.40.08', 720), fps='60'),
                  video(300, 'vp09.00.40.08', 720, approxDurationMs='long'),
                  dict(video(299, 'vp09.00.40.08', 720), itag='299'),
                  dict(video(297, 'vp09.00.40.08', 720), itag=True),
                  audio(141, bitrate='high'), audio(142, audioTrack='en'),
                  audio(143, audioTrack={'id': 4, 'displayName': 'English'}),
                  audio(144, audioChannels='2'), audio(145, approxDurationMs='\u00b2'),
                  audio(146, track=('en.4', 'English\x00', True)),
                  audio(147, track=('en\x01.4', 'English', True)),
                  audio(148, track=('en.4', 'English \ud800', True)),
                  audio(149, audioSampleRate='44\x00'),
                  audio(158, audioSampleRate='\u0664\u0664\u0661'),
                  dict(audio(150), url=URL % 150 + '\x1f'),
                  dict(audio(151), mimeType='audio/mp4; codecs="mp4a.40.2\x02"'),
                  audio(152, bitrate=999998, approxDurationMs='9' * 19),
                  audio(153, bitrate=999999, approxDurationMs='9' * 4301),
                  audio(154, bitrate=10 ** 5000), audio(155, approxDurationMs=10 ** 5000),
                  audio(156, audioChannels=-2), audio(159, bitrate=10 ** 18),
                  video(298, 'vp09.00.40.08', 720, indexRange={'start': '2000', 'end': '220'}),
                  audio(157, initRange={'start': '10', 'end': '9'}),
                  None, 'format', 42, ['itag']]
        root = parse(dash.manifest(broken + [video(303, 'vp09.00.41.08', 1080), audio(140)]))
        self.assertEqual([[303], [140]], [itags(s) for s in sets(root)])

    def test_no_manifest_without_video_or_mp4_audio(self):
        self.assertIsNone(dash.manifest(None))
        self.assertIsNone(dash.manifest([]))
        self.assertIsNone(dash.manifest([audio(140)]))
        self.assertIsNone(dash.manifest([video(303, 'vp09.00.41.08', 1080), audio(251, 'opus', 'webm')]))

    def test_urls_and_byte_ranges_survive_xml(self):
        rep = sets(parse(dash.manifest(FOUR_K)))[0].find('d:Representation', NS)
        self.assertEqual(URL % 315, rep.find('d:BaseURL', NS).text)
        base = rep.find('d:SegmentBase', NS)
        self.assertEqual(('220-1999', '0-219'),
                         (base.get('indexRange'), base.find('d:Initialization', NS).get('range')))

    def test_representation_attributes(self):
        rep = sets(parse(dash.manifest(FOUR_K)))[0].find('d:Representation', NS)
        self.assertEqual(('vp09.00.51.08', '3840', '2160', '21600060'),
                         (rep.get('codecs'), rep.get('width'), rep.get('height'), rep.get('bandwidth')))
        audio_rep = sets(parse(dash.manifest(FOUR_K)))[1].find('d:Representation', NS)
        self.assertEqual(('mp4a.40.2', '44100'), (audio_rep.get('codecs'), audio_rep.get('audioSamplingRate')))
        self.assertEqual('2', audio_rep.find('d:AudioChannelConfiguration', NS).get('value'))

    def test_duration_is_the_longest_stream(self):
        root = parse(dash.manifest(FOUR_K))
        self.assertEqual(('PT213.800S', 'static'), (root.get('mediaPresentationDuration'), root.get('type')))

    def test_dubbed_audio_tracks_are_separate_sets_with_the_original_as_default(self):
        formats = [video(303, 'vp09.00.41.08', 1080),
                   audio(140, track=('de.3', 'German', False)),
                   audio(140, track=('en.4', 'English original', True)),
                   audio(139, 'mp4a.40.5', bitrate=49000, track=('en.4', 'English original', True))]
        audio_sets = sets(parse(dash.manifest(formats)))[1:]
        self.assertEqual(['en', 'de'], [s.get('lang') for s in audio_sets])
        self.assertEqual([['main'], []], [[r.get('value') for r in s.findall('d:Role', NS)]
                                          for s in audio_sets])
        # inputstream.adaptive reads the custom name and original attributes.
        self.assertEqual(['English original', 'German'], [s.get('name') for s in audio_sets])
        self.assertEqual(['true', None], [s.get('original') for s in audio_sets])
        self.assertEqual([[140], [140]], [itags(s) for s in audio_sets])

    def test_the_manifest_is_deterministic(self):
        self.assertEqual(dash.manifest(FOUR_K), dash.manifest(list(reversed(FOUR_K))))


class ManifestNameTests(unittest.TestCase):
    def test_a_video_id_gives_the_manifest_name(self):
        self.assertEqual('dash-%s.mpd' % VIDEO_ID, dash.manifest_name(VIDEO_ID))
        self.assertEqual('dash-a_B-c_D-e_F.mpd', dash.manifest_name('a_B-c_D-e_F'))

    def test_anything_but_an_11_character_id_is_refused(self):
        for value in ('', 'short', VIDEO_ID + 'x', '../../etc/p', 'dQw4w9WgXc/', 'dQw4w9WgXc.',
                      'dQw4w9WgXc\x00', ' dQw4w9WgXc', 'dQw4w9WgXc\n', 'd\u0663w4w9WgXcQ'[:11],
                      None, 12345678901, b'dQw4w9WgXcQ'):
            with self.subTest(value=value):
                self.assertIsNone(dash.manifest_name(value))


class ManifestStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / 'dash'
        self.now = 1_000_000.0
        self.store = dash.ManifestStore(str(self.directory), max_files=3, max_age=3600,
                                        clock=lambda: self.now)

    def write(self, video_id, text='<MPD/>', age=0):
        name = self.store.write(video_id, text)
        os.utime(self.directory / name, (self.now - age, self.now - age))
        return name

    def test_write_then_read_round_trips(self):
        name = self.store.write(VIDEO_ID, '<MPD>\u00e9</MPD>')
        self.assertEqual('dash-%s.mpd' % VIDEO_ID, name)
        self.assertEqual('<MPD>\u00e9</MPD>'.encode('utf-8'), self.store.read(name))
        self.assertEqual(str(self.directory / name), self.store.path(name))

    def test_write_replaces_the_old_manifest_and_leaves_no_temp_file(self):
        self.store.write(VIDEO_ID, 'old')
        self.store.write(VIDEO_ID, 'new')
        self.assertEqual(['dash-%s.mpd' % VIDEO_ID], os.listdir(self.directory))
        self.assertEqual(b'new', self.store.read('dash-%s.mpd' % VIDEO_ID))

    def test_bad_video_ids_write_nothing(self):
        for value in ('../evil_name', 'x' * 12, None):
            with self.subTest(value=value):
                self.assertIsNone(self.store.write(value, '<MPD/>'))
        self.assertFalse(self.directory.exists())

    def test_read_refuses_names_outside_the_store(self):
        self.directory.mkdir()
        (self.directory / 'secret.json').write_text('{}')
        for name in ('secret.json', '../secret.json', 'dash-../../x.mpd', '/etc/passwd',
                     'dash-%s.mpd/x' % VIDEO_ID, 'dash-missing0000.mpd', None):
            with self.subTest(name=name):
                self.assertIsNone(self.store.read(name))
                if name != 'dash-missing0000.mpd':
                    self.assertIsNone(self.store.path(name))

    def test_old_manifests_are_pruned_to_the_newest_files(self):
        ids = ['aaaaaaaaaa%d' % index for index in range(5)]
        for age, video_id in zip((50, 40, 30, 20, 10), ids):
            self.write(video_id, age=age)
        self.write(VIDEO_ID)
        self.assertEqual(sorted(dash.manifest_name(v) for v in (ids[3], ids[4], VIDEO_ID)),
                         sorted(os.listdir(self.directory)))

    def test_expired_manifests_and_stale_temp_files_are_pruned(self):
        self.write('aaaaaaaaaa0', age=7200)
        self.directory.joinpath('.dash-crashed.tmp').write_text('half')
        os.utime(self.directory / '.dash-crashed.tmp', (self.now - 7200, self.now - 7200))
        self.directory.joinpath('.dash-writing.tmp').write_text('busy')
        os.utime(self.directory / '.dash-writing.tmp', (self.now, self.now))
        self.directory.joinpath('notes.txt').write_text('keep')
        os.utime(self.directory / 'notes.txt', (self.now - 7200, self.now - 7200))
        self.write(VIDEO_ID)
        self.assertEqual(sorted(['.dash-writing.tmp', 'notes.txt', 'dash-%s.mpd' % VIDEO_ID]),
                         sorted(os.listdir(self.directory)))


    def test_non_aac_mp4_audio_like_ec3_and_iamf_is_skipped(self):
        fmts = [
            video(315, 'vp9', 2160, fps=60),
            audio(140, 'mp4a.40.2', bitrate=131000),
            audio(328, 'ec-3', bitrate=384000),
            audio(773, 'iamf.000.000.Opus', bitrate=900000),
        ]
        xml = dash.manifest(fmts)
        self.assertIsNotNone(xml)
        self.assertIn('id="140"', xml)
        self.assertNotIn('id="328"', xml)
        self.assertNotIn('id="773"', xml)


if __name__ == '__main__':
    unittest.main()
