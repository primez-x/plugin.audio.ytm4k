# -*- coding: utf-8 -*-
"""
    YTM4K - Zero-server LAN room discovery via UDP beacons.

    Each Kodi instance running YTM4K periodically broadcasts a compact JSON
    beacon containing its device UUID, room name, HTTP port, and brief
    now-playing status. Any YTM4K Web-Cast UI can list every Kodi room on
    the local network with zero central server.

    Pure Python 3 standard library.

    SPDX-License-Identifier: GPL-2.0-only
"""

import json
import socket
import threading
import time


DISCOVERY_PORT = 48765
PROTOCOL = 'ytm4k-peer-v1'
BEACON_INTERVAL = 10.0
PEER_TTL = 35.0


def get_local_ip():
    """Return the host's primary outbound LAN IPv4 address (no packets sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(('10.255.255.255', 1))
        ip = sock.getsockname()[0]
        return ip if ip and not ip.startswith('127.') else '127.0.0.1'
    except OSError:
        return '127.0.0.1'
    finally:
        sock.close()


def encode_beacon(device_uuid, room_name, http_port, playing_title='', playback_mode='audio_only'):
    payload = {
        'proto': PROTOCOL,
        'uuid': str(device_uuid),
        'name': str(room_name or 'Kodi YTM4K')[:64],
        'port': int(http_port),
        'now_playing': str(playing_title or '')[:120],
        'mode': str(playback_mode or 'audio_only'),
    }
    return json.dumps(payload, separators=(',', ':')).encode('utf-8')


def decode_beacon(raw, sender_ip):
    """Parse a raw UDP beacon into a normalized peer dict, or None if invalid."""
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('proto') != PROTOCOL:
        return None
    peer_uuid = str(data.get('uuid') or '').strip()
    port = data.get('port')
    if not peer_uuid or not isinstance(port, int) or not (1024 <= port <= 65535):
        return None
    return {
        'uuid': peer_uuid,
        'name': str(data.get('name') or 'Kodi YTM4K')[:64],
        'ip': str(sender_ip),
        'port': port,
        'url': 'http://%s:%d/' % (sender_ip, port),
        'now_playing': str(data.get('now_playing') or '')[:120],
        'mode': str(data.get('mode') or 'audio_only'),
    }


class PeerDiscovery(object):
    """UDP LAN peer broadcaster and registry."""

    def __init__(self, device_uuid, room_name, http_port, get_brief=None,
                 port=DISCOVERY_PORT, log=None):
        self.device_uuid = str(device_uuid)
        self.room_name = str(room_name or 'Kodi YTM4K')
        self.http_port = int(http_port)
        self._get_brief = get_brief or (lambda: ('', 'audio_only'))
        self.port = int(port)
        self._log = log or (lambda msg: None)

        self._lock = threading.Lock()
        self._peers = {}
        self._stop = threading.Event()
        self._sock = None
        self._listen_thread = None
        self._beacon_thread = None

    def ingest_packet(self, raw, sender_ip, now=None):
        peer = decode_beacon(raw, sender_ip)
        if peer is None or peer['uuid'] == self.device_uuid:
            return False
        ts = time.time() if now is None else now
        peer['last_seen'] = ts
        with self._lock:
            self._peers[peer['uuid']] = peer
        return True

    def list_rooms(self, self_ip=None, now=None):
        """Return self plus all live LAN sibling rooms, sorted with self first."""
        ts = time.time() if now is None else now
        title, mode = self._get_brief()
        ip = self_ip or get_local_ip()
        rooms = [{
            'uuid': self.device_uuid,
            'name': self.room_name,
            'ip': ip,
            'port': self.http_port,
            'url': 'http://%s:%d/' % (ip, self.http_port),
            'now_playing': title,
            'mode': mode,
            'is_self': True,
        }]
        with self._lock:
            stale = [uid for uid, p in self._peers.items() if (ts - p['last_seen']) > PEER_TTL]
            for uid in stale:
                del self._peers[uid]
            siblings = sorted(self._peers.values(), key=lambda p: p['name'].lower())
            for peer in siblings:
                entry = dict(peer)
                entry.pop('last_seen', None)
                entry['is_self'] = False
                rooms.append(entry)
        return rooms

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(('', self.port))
        sock.settimeout(5.0)
        self._sock = sock
        self._listen_thread = threading.Thread(target=self._listen_loop, name='ytm4k-peer-rx', daemon=True)
        self._beacon_thread = threading.Thread(target=self._beacon_loop, name='ytm4k-peer-tx', daemon=True)
        self._listen_thread.start()
        self._beacon_thread.start()

    def _listen_loop(self):
        while not self._stop.is_set():
            try:
                raw, addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            self.ingest_packet(raw, addr[0])

    def _beacon_loop(self):
        while not self._stop.is_set():
            try:
                title, mode = self._get_brief()
                packet = encode_beacon(self.device_uuid, self.room_name, self.http_port, title, mode)
                self._sock.sendto(packet, ('255.255.255.255', self.port))
            except OSError as exc:
                self._log('Peer beacon send failed: %s' % exc)
            self._stop.wait(BEACON_INTERVAL)

    def stop(self):
        self._stop.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for thread in (self._listen_thread, self._beacon_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
