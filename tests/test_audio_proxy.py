"""Failure modes of the local audio proxy that Kodi plays from.

Kodi seeks with HTTP byte ranges, a signed googlevideo URL expires after
some hours (HTTP 403), and a gap between tracks comes from the time the
next track needs to start. The proxy runs here on a real loopback HTTP
server; an in-memory upstream stands in for googlevideo, so no test uses
the network.
"""
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import random
import re
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import audio_proxy  # noqa: E402

DATA = random.Random(7).randbytes(5000)
OTHER = random.Random(8).randbytes(6000)
HEAD = 1000
ID = 'dQw4w9WgXcQ'
IDS = ['track%06d' % index for index in range(5)]
MIME = 'audio/webm; codecs="opus"'


class Response(object):
    def __init__(self, status, headers, body):
        self.status, self.headers, self._body = status, headers, io.BytesIO(body)
        self.closed = threading.Event()

    def read(self, size=-1):
        return self._body.read(size)

    def close(self):
        self.closed.set()


class StuckResponse(Response):
    """An upstream answer whose bytes never come; close() ends the read."""

    def read(self, size=-1):
        self.closed.wait(10)
        raise ValueError('read of closed file')


class Upstream(object):
    """In-memory googlevideo with byte ranges, expired URLs, and a request log."""

    def __init__(self):
        self.files, self.expired, self.requests = {}, set(), []
        self.truncate, self.stuck, self.ignore_range = {}, set(), set()
        self.gate = threading.Event()
        self.gate.set()
        self.responses = []

    def __call__(self, request):
        url, header = request.full_url, request.get_header('Range')
        self.requests.append((url, header))
        self.gate.wait(10)
        if url in self.expired:
            raise urllib.error.HTTPError(url, 403, 'Forbidden', {}, None)
        data = self.files[url]
        if url in self.stuck:
            response = StuckResponse(206, {'Content-Range': 'bytes 0-%d/%d' % (HEAD - 1, len(data))}, b'')
        elif url in self.ignore_range:
            response = Response(200, {'Content-Length': str(len(data))}, data)
        else:
            match = re.fullmatch(r'bytes=(\d+)-(\d*)', header)
            start = int(match[1])
            if start >= len(data):
                raise urllib.error.HTTPError(url, 416, 'Range Not Satisfiable', {}, None)
            end = min(int(match[2]) if match[2] else len(data) - 1, len(data) - 1)
            body = data[start:end + 1][:self.truncate.pop(url, None)]
            response = Response(206, {'Content-Range': 'bytes %d-%d/%d' % (start, end, len(data))}, body)
        self.responses.append(response)
        return response


class Resolver(object):
    """Each call gives the next signed URL of a video."""

    def __init__(self, upstream):
        self.upstream, self.calls, self.error = upstream, [], None

    def url(self, video_id, number):
        return 'https://rr1.googlevideo.com/videoplayback?id=%s&n=%d' % (video_id, number)

    def __call__(self, video_id):
        self.calls.append(video_id)
        if self.error:
            raise self.error
        url = self.url(video_id, self.calls.count(video_id))
        self.upstream.files.setdefault(url, DATA)
        return {'url': url, 'mime': MIME, 'headers': {'User-Agent': 'test'}, 'duration': 213}


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.upstream = Upstream()
        self.resolver = Resolver(self.upstream)
        self.manager = audio_proxy.AudioProxyManager(
            self.resolver, prebuffer_bytes=HEAD, max_cache_tracks=3, url_ttl=1800,
            upstream_opener=self.upstream, clock=lambda: self.now[0])
        self.addCleanup(self.manager.close)
        manager = self.manager

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def route(self):
                manager.serve_request(self, self.path.rpartition('/')[2])

            do_GET = do_HEAD = do_POST = route

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, video_id=ID, method='GET', byte_range=None):
        request = urllib.request.Request('http://127.0.0.1:%d/audio/%s' % (self.server.server_address[1], video_id),
                                         method=method)
        if byte_range:
            request.add_header('Range', byte_range)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read()

    def url(self, video_id=ID, number=1):
        return self.resolver.url(video_id, number)

    def prebuffer(self, video_id=ID):
        ready = self.manager.prebuffer(video_id)
        self.assertTrue(ready.wait(5))
        return ready

    # Ranges

    def test_a_full_get_streams_the_whole_file(self):
        status, headers, body = self.request()
        self.assertEqual((200, DATA), (status, body))
        self.assertEqual(('5000', 'bytes', MIME, None),
                         (headers['Content-Length'], headers['Accept-Ranges'], headers['Content-Type'],
                          headers['Content-Range']))
        self.assertEqual([(self.url(), 'bytes=0-')], self.upstream.requests)

    def test_a_closed_range_gives_206_with_the_inclusive_end(self):
        status, headers, body = self.request(byte_range='bytes=100-199')
        self.assertEqual((206, DATA[100:200]), (status, body))
        self.assertEqual(('bytes 100-199/5000', '100'), (headers['Content-Range'], headers['Content-Length']))

    def test_an_open_range_runs_to_the_end(self):
        status, headers, body = self.request(byte_range='bytes=4000-')
        self.assertEqual((206, DATA[4000:], 'bytes 4000-4999/5000'), (status, body, headers['Content-Range']))

    def test_a_suffix_range_gives_the_last_bytes(self):
        status, headers, body = self.request(byte_range='bytes=-500')
        self.assertEqual((206, DATA[-500:], 'bytes 4500-4999/5000'), (status, body, headers['Content-Range']))

    def test_an_end_past_the_file_is_clamped(self):
        status, headers, body = self.request(byte_range='bytes=4900-99999')
        self.assertEqual((206, DATA[4900:], 'bytes 4900-4999/5000'), (status, body, headers['Content-Range']))

    def test_a_range_past_the_end_gives_416(self):
        for _ in range(2):  # Size unknown on the first request, cached on the second.
            status, headers, _ = self.request(byte_range='bytes=5000-')
            self.assertEqual((416, 'bytes */5000'), (status, headers['Content-Range']))
        self.assertEqual(416, self.request(byte_range='bytes=-0')[0])

    def test_invalid_or_multiple_ranges_give_the_whole_file(self):
        for header in ('bytes=9-3', 'bytes=0-1,5-6', 'items=0-1', 'bytes=-', 'bytes=x-1'):
            with self.subTest(header=header):
                self.assertEqual((200, DATA), self.request(byte_range=header)[::2])

    def test_head_gives_the_size_without_a_body(self):
        status, headers, body = self.request(method='HEAD')
        self.assertEqual((200, '5000', b''), (status, headers['Content-Length'], body))
        status, headers, body = self.request(method='HEAD', byte_range='bytes=10-19')
        self.assertEqual((206, '10', 'bytes 10-19/5000', b''),
                         (status, headers['Content-Length'], headers['Content-Range'], body))

    def test_upstream_that_ignores_ranges_still_serves_the_range(self):
        self.upstream.ignore_range.add(self.url())
        self.assertEqual((206, DATA[100:200]), self.request(byte_range='bytes=100-199')[::2])

    # Expired URLs

    def test_an_expired_url_is_resolved_again_once(self):
        self.upstream.expired.add(self.url())
        self.assertEqual((200, DATA), self.request()[::2])
        self.assertEqual([ID, ID], self.resolver.calls)
        self.assertEqual([self.url(), self.url(number=2)], [url for url, _ in self.upstream.requests])

    def test_a_url_that_stays_expired_fails_without_a_loop(self):
        self.upstream.expired.update({self.url(), self.url(number=2)})
        self.assertEqual(502, self.request()[0])
        self.assertEqual([ID, ID], self.resolver.calls)

    def test_the_resolved_url_is_cached_until_the_ttl(self):
        self.request()
        self.request(byte_range='bytes=10-20')
        self.assertEqual([ID], self.resolver.calls)
        self.now[0] += 1801
        self.request(byte_range='bytes=10-20')
        self.assertEqual([ID, ID], self.resolver.calls)

    def test_another_file_after_resolving_again_is_served_with_its_own_size(self):
        self.prebuffer()
        self.upstream.files[self.url(number=2)] = OTHER
        self.upstream.expired.add(self.url())
        status, headers, body = self.request(byte_range='bytes=2000-')
        self.assertEqual((206, OTHER[2000:], 'bytes 2000-5999/6000'), (status, body, headers['Content-Range']))
        # The old head belongs to the old file and is gone.
        self.assertEqual((200, OTHER), self.request()[::2])

    def test_resolver_failures_give_502(self):
        answers = [RuntimeError('video unavailable'),
                   {'url': 'file:///etc/passwd', 'mime': MIME, 'headers': {}, 'duration': 1},
                   {'url': self.url(), 'mime': 'audio/mp4\r\nX-Evil: 1', 'headers': {}, 'duration': 1},
                   {'url': self.url(), 'mime': MIME, 'headers': {'X': 'a\r\nb'}, 'duration': 1},
                   {'url': self.url(), 'mime': MIME, 'headers': {}, 'duration': -1}, None]
        for answer in answers:
            with self.subTest(answer=answer):
                manager = audio_proxy.AudioProxyManager(
                    lambda video_id, answer=answer: _raise_or_return(answer), upstream_opener=self.upstream)
                handler = FakeHandler()
                manager.serve_request(handler, ID)
                self.assertEqual(502, handler.status)
        self.assertEqual([], self.upstream.requests)

    # Prebuffer

    def test_prebuffer_loads_only_the_head(self):
        self.prebuffer()
        self.assertEqual([(self.url(), 'bytes=0-999')], self.upstream.requests)
        self.assertEqual(HEAD, self.manager.cached_bytes())

    def test_a_prebuffered_head_is_served_without_upstream(self):
        self.prebuffer()
        del self.upstream.requests[:]
        self.assertEqual((206, DATA[:HEAD]), self.request(byte_range='bytes=0-999')[::2])
        self.assertEqual((206, DATA[200:300]), self.request(byte_range='bytes=200-299')[::2])
        self.assertEqual([], self.upstream.requests)

    def test_a_full_get_continues_after_the_head_from_upstream(self):
        self.prebuffer()
        del self.upstream.requests[:]
        self.assertEqual((200, DATA), self.request()[::2])
        self.assertEqual([(self.url(), 'bytes=1000-4999')], self.upstream.requests)

    def test_a_range_across_the_head_end_continues_from_upstream(self):
        self.prebuffer()
        del self.upstream.requests[:]
        self.assertEqual((206, DATA[500:1500]), self.request(byte_range='bytes=500-1499')[::2])
        self.assertEqual([(self.url(), 'bytes=1000-1499')], self.upstream.requests)

    def test_a_range_after_the_head_goes_upstream(self):
        self.prebuffer()
        del self.upstream.requests[:]
        self.assertEqual((206, DATA[2000:2100]), self.request(byte_range='bytes=2000-2099')[::2])
        self.assertEqual([(self.url(), 'bytes=2000-2099')], self.upstream.requests)

    def test_an_expired_url_does_not_matter_inside_the_head(self):
        self.prebuffer()
        self.upstream.expired.add(self.url())
        self.now[0] += 99999
        self.assertEqual((206, DATA[:100]), self.request(byte_range='bytes=0-99')[::2])
        self.assertEqual([ID], self.resolver.calls)

    def test_a_file_smaller_than_the_head_is_cached_whole(self):
        small = DATA[:300]
        self.upstream.files[self.url()] = small
        self.prebuffer()
        del self.upstream.requests[:]
        self.assertEqual((200, small), self.request()[::2])
        self.assertEqual([], self.upstream.requests)

    def test_a_request_waits_for_a_running_prebuffer_instead_of_a_second_download(self):
        self.upstream.gate.clear()
        ready = self.manager.prebuffer(ID)
        result = []
        client = threading.Thread(target=lambda: result.append(self.request()))
        client.start()
        self.assertFalse(ready.wait(0.2))
        self.upstream.gate.set()
        client.join(10)
        self.assertEqual((200, DATA), result[0][::2])
        self.assertEqual([(self.url(), 'bytes=0-999'), (self.url(), 'bytes=1000-4999')], self.upstream.requests)

    def test_a_second_prebuffer_reuses_the_head(self):
        first = self.prebuffer()
        self.assertIs(first, self.manager.prebuffer(ID))
        self.assertEqual(1, len(self.upstream.requests))

    def test_the_cache_holds_at_most_max_tracks(self):
        for video_id in IDS[:4]:
            self.prebuffer(video_id)
        self.assertEqual(3 * HEAD, self.manager.cached_bytes())
        del self.upstream.requests[:]
        self.assertEqual((206, DATA[:100]), self.request(IDS[0], byte_range='bytes=0-99')[::2])
        self.assertEqual([self.url(IDS[0], 2)], [url for url, _ in self.upstream.requests])
        del self.upstream.requests[:]
        self.request(IDS[3], byte_range='bytes=0-99')
        self.assertEqual([], self.upstream.requests)

    def test_invalidate_aborts_a_running_prebuffer(self):
        self.upstream.stuck.add(self.url())
        ready = self.manager.prebuffer(ID)
        self._wait_for_response()
        self.manager.invalidate(ID)
        self.assertTrue(ready.wait(5))
        self.assertTrue(self.upstream.responses[0].closed.is_set())
        self.assertEqual(0, self.manager.cached_bytes())

    def test_invalidate_all_forgets_every_track(self):
        self.prebuffer(IDS[0])
        self.prebuffer(IDS[1])
        self.manager.invalidate()
        self.assertEqual(0, self.manager.cached_bytes())
        self.request(IDS[0], byte_range='bytes=0-9')
        self.assertEqual(2, self.resolver.calls.count(IDS[0]))

    def test_close_stops_the_prebuffer_threads_and_new_work(self):
        self.upstream.stuck.add(self.url())
        ready = self.manager.prebuffer(ID)
        self._wait_for_response()
        worker = [t for t in threading.enumerate() if t.name == 'ytm4k-prebuffer-%s' % ID][0]
        self.manager.close()
        self.assertTrue(ready.is_set())
        self.assertFalse(worker.is_alive())
        self.assertIsNone(self.manager.prebuffer(IDS[1]))
        self.assertEqual(503, self.request(IDS[1])[0])

    def test_prebuffer_refuses_bad_ids(self):
        for value in ('../x', 'short', None):
            self.assertIsNone(self.manager.prebuffer(value))
        self.assertEqual([], self.resolver.calls)

    # Connections

    def test_a_dropped_upstream_connection_resumes_at_the_offset(self):
        self.upstream.truncate[self.url()] = 1234
        self.assertEqual((200, DATA), self.request()[::2])
        self.assertEqual([(self.url(), 'bytes=0-'), (self.url(), 'bytes=1234-4999')], self.upstream.requests)

    def test_bad_ids_give_404_and_other_methods_405(self):
        self.assertEqual(404, self.request('bad')[0])
        status, headers, _ = self.request(method='POST')
        self.assertEqual((405, 'GET, HEAD'), (status, headers['Allow']))
        self.assertEqual([], self.resolver.calls)

    def _wait_for_response(self):
        for _ in range(500):
            if self.upstream.responses:
                return
            threading.Event().wait(0.01)
        self.fail('no upstream response')


def _raise_or_return(answer):
    if isinstance(answer, Exception):
        raise answer
    return answer


class FakeHandler(object):
    command = 'GET'

    def __init__(self):
        self.headers, self.status, self.wfile = {}, None, io.BytesIO()

    def send_error(self, code):
        self.status = code

    def send_response(self, code):
        self.status = code

    def send_header(self, name, value):
        pass

    def end_headers(self):
        pass


class RangeTests(unittest.TestCase):
    def test_parse_range(self):
        cases = {None: None, '': None, 'bytes=0-': (0, None), 'bytes=5-9': (5, 9), 'bytes=-7': (None, 7),
                 ' bytes = 5 - 9 ': (5, 9), 'bytes=9-5': None, 'bytes=0-1,4-5': None, 'bits=0-1': None,
                 'bytes=' + '9' * 19 + '-': None, 'bytes=\u0661-': None}
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(expected, audio_proxy.parse_range(header))

    def test_satisfy(self):
        cases = [(None, 10, (0, 9)), ((0, None), 10, (0, 9)), ((3, 50), 10, (3, 9)), ((10, None), 10, None),
                 ((None, 4), 10, (6, 9)), ((None, 40), 10, (0, 9)), ((None, 0), 10, None), ((0, None), 0, None)]
        for spec, size, expected in cases:
            with self.subTest(spec=spec, size=size):
                self.assertEqual(expected, audio_proxy.satisfy(spec, size))


if __name__ == '__main__':
    unittest.main()
