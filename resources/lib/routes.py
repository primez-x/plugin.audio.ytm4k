# -*- coding: utf-8 -*-
"""
    YTM4K - Canonical plugin URL builder and parser.

    Supports fixed paths for Kodi widgets and skin hubs (Arctic Fuse 3 / Starlight)
    plus SpotifyKodiConnect-compatible search query actions.

    SPDX-License-Identifier: GPL-2.0-only
"""

from urllib.parse import parse_qs, urlencode, urlparse


PLUGIN_BASE = 'plugin://plugin.audio.ytm4k/'


def build_url(base, path='', **params):
    root = (base or PLUGIN_BASE).rstrip('/')
    clean_path = str(path or '').strip('/')
    url = '%s/%s' % (root, clean_path) if clean_path else root + '/'
    filtered = {}
    for key, value in params.items():
        if value is not None and value != '':
            filtered[key] = str(value)
    if filtered:
        return '%s?%s' % (url, urlencode(filtered))
    return url


def parse_route(url, query_string=''):
    """Return (segments_tuple, params_dict) from Kodi plugin argv[0] and argv[2]."""
    parsed = urlparse(url or '')
    segments = tuple(part for part in parsed.path.split('/') if part)
    raw_query = query_string.lstrip('?') if query_string else parsed.query
    parsed_qs = parse_qs(raw_query, keep_blank_values=False)
    params = {k: v[0] for k, v in parsed_qs.items() if v}
    return segments, params
