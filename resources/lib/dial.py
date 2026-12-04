# -*- coding: utf-8 -*-
"""
    YTM4K - DIAL (Discovery and Launch) SSDP responder and XML endpoints.

    Advertises Kodi on the local network as a DIAL YouTube receiver so the
    official YouTube mobile app and desktop browser discover Kodi natively
    and hand off pairing/playback to the YouTube Lounge receiver.

    Pure Python 3 standard library.

    SPDX-License-Identifier: GPL-2.0-only
"""

from email.utils import formatdate
import socket
import struct
import threading
from urllib.parse import parse_qs
from xml.sax.saxutils import escape


SSDP_ADDR = '239.255.255.250'
SSDP_PORT = 1900
DIAL_ST = 'urn:dial-multiscreen-org:service:dial:1'
DIAL_NS = 'urn:dial-multiscreen-org:schemas:dial'


def device_description_xml(friendly_name, device_uuid, base_url):
    """Return UPnP/DIAL device description XML for /dial/dd.xml."""
    safe_name = escape(str(friendly_name or 'Kodi YTM4K'))
    safe_uuid = escape(str(device_uuid))
    safe_base = escape(str(base_url).rstrip('/'))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
        '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
        '  <URLBase>%s</URLBase>\n'
        '  <device>\n'
        '    <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>\n'
        '    <friendlyName>%s</friendlyName>\n'
        '    <manufacturer>YTM4K</manufacturer>\n'
        '    <modelName>YTM4K Kodi Receiver</modelName>\n'
        '    <UDN>uuid:%s</UDN>\n'
        '  </device>\n'
        '</root>\n' % (safe_base, safe_name, safe_uuid)
    )


def youtube_app_xml(state='stopped', screen_id='', allow_stop=True):
    """Return DIAL /dial/apps/YouTube status XML.

    Senders show "Playing YouTube" for a running app, so report 'running' only
    while a cast session is active. After a launch POST, the YouTube Music iOS
    app polls this status until additionalData carries the Lounge screenId,
    then joins that screen.
    """
    safe_state = state if state in ('running', 'stopped') else 'stopped'
    link = ''
    additional = ''
    if safe_state == 'running':
        link = '  <link rel="run" href="run"/>\n'
        if screen_id:
            additional = (
                '  <additionalData>\n'
                '    <screenId>%s</screenId>\n'
                '  </additionalData>\n' % escape(str(screen_id))
            )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<service xmlns="%s" dialVer="2.1">\n'
        '  <name>YouTube</name>\n'
        '  <options allowStop="%s"/>\n'
        '  <state>%s</state>\n'
        '%s'
        '%s'
        '</service>\n'
        % (DIAL_NS, 'true' if allow_stop else 'false', safe_state, link, additional)
    )


def parse_launch_payload(raw_body):
    """Parse POST /dial/apps/YouTube form body (pairingCode, v, list, theme, topic).

    The YouTube Music iOS app sends theme=cl with topic=music, then joins the
    Lounge with the YouTube Music theme 'm'.
    """
    if isinstance(raw_body, bytes):
        raw_body = raw_body.decode('utf-8', errors='replace')
    parsed = parse_qs(raw_body or '', keep_blank_values=False)
    return {
        'pairing_code': (parsed.get('pairingCode') or [''])[0],
        'video_id': (parsed.get('v') or [''])[0],
        'playlist_id': (parsed.get('list') or [''])[0],
        'theme': (parsed.get('theme') or [''])[0],
        'topic': (parsed.get('topic') or [''])[0],
    }


def build_ssdp_response(location_url, device_uuid, st=DIAL_ST):
    """Format an SSDP M-SEARCH unicast response packet."""
    return (
        'HTTP/1.1 200 OK\r\n'
        'CACHE-CONTROL: max-age=1800\r\n'
        'DATE: %s\r\n'
        'EXT:\r\n'
        'LOCATION: %s\r\n'
        'OPT: "http://schemas.upnp.org/upnp/1/0/"; ns=01\r\n'
        'SERVER: Linux/5.0 UPnP/1.1 YTM4K/0.1\r\n'
        'ST: %s\r\n'
        'USN: uuid:%s::%s\r\n'
        'BOOTID.UPNP.ORG: 1\r\n'
        '\r\n' % (formatdate(usegmt=True), location_url, st, device_uuid, st)
    ).encode('utf-8')


def is_dial_msearch(packet):
    """Return True when a raw UDP datagram is a DIAL or ssdp:all M-SEARCH."""
    if isinstance(packet, bytes):
        text = packet.decode('utf-8', errors='ignore')
    else:
        text = str(packet)
    upper = text.upper()
    if not upper.startswith('M-SEARCH '):
        return False
    return (DIAL_ST.upper() in upper) or ('SSDP:ALL' in upper) or ('UPNP:ROOTDEVICE' in upper)


class SSDPResponder(object):
    """Background UDP multicast listener replying to DIAL M-SEARCH queries."""

    def __init__(self, location_url, device_uuid, log=None):
        self.location_url = location_url
        self.device_uuid = device_uuid
        self._log = log or (lambda msg: None)
        self._stop = threading.Event()
        self._sock = None
        self._thread = None

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(('', SSDP_PORT))
        mreq = struct.pack('4sl', socket.inet_aton(SSDP_ADDR), socket.INADDR_ANY)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.settimeout(5.0)
        self._sock = sock
        self._thread = threading.Thread(target=self._run, name='ytm4k-ssdp', daemon=True)
        self._thread.start()

    def _run(self):
        payload = build_ssdp_response(self.location_url, self.device_uuid)
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if is_dial_msearch(data):
                try:
                    self._sock.sendto(payload, addr)
                except OSError as exc:
                    self._log('SSDP reply failed: %s' % exc)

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
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
