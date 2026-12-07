# -*- coding: utf-8 -*-
"""
    YTM4K - SQLite WAL store for cache, local history, favorites, playlists,
    video counterpart mapping, lyrics cache, and 0600 OAuth credentials.

    Pure standard-library Python (sqlite3 + json + os). Safe across plugin
    processes and the background Kodi service via WAL mode and busy_timeout.

    SPDX-License-Identifier: GPL-2.0-only
"""

from contextlib import contextmanager
import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
import weakref

from models import normalize_track, valid_video_id


DB_FILENAME = 'ytm4k.db'
CREDS_FILENAME = 'oauth_credentials.json'
MAX_HISTORY = 500
MAX_SEARCHES = 50
STALE_CATALOG_MAX_AGE = 7 * 86400
# PRAGMA user_version of a database with the complete schema below. Raise the value when the schema changes.
SCHEMA_VERSION = 1
_JSON_SEP = (',', ':')


def _json_dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=_JSON_SEP)


class _ConnHolder(object):
    """Thread-local owner of one SQLite connection; the connection closes when the owner thread exits."""

    __slots__ = ('conn', '__weakref__')

    def __init__(self, conn):
        self.conn = conn


def _close_holders(holders, lock):
    with lock:
        items = list(holders)
        holders.clear()
    for holder in items:
        try:
            holder.conn.close()
        except Exception:
            pass


class Store(object):
    """Persistent local state and TTL metadata cache backed by SQLite WAL."""

    def __init__(self, profile_dir):
        self.profile_dir = str(profile_dir)
        os.makedirs(self.profile_dir, exist_ok=True)
        self.db_path = os.path.join(self.profile_dir, DB_FILENAME)
        self.creds_path = os.path.join(self.profile_dir, CREDS_FILENAME)
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        # Weak references only: thread exit drops the thread-local holder, which closes the connection.
        self._conns = weakref.WeakSet()
        self._oauth_lock = threading.Lock()
        self._oauth_stat = None
        self._oauth_cache = None
        self._oauth_version = 0
        self._kv_version = 0
        self._finalizer = weakref.finalize(self, _close_holders, self._conns, self._conns_lock)
        self._init_db()

    def _open_conn(self):
        # Each thread owns a dedicated connection via self._local; check_same_thread=False lets Store.close() close worker connections on shutdown.
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('PRAGMA busy_timeout=15000')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA cache_size=-4000')
        holder = _ConnHolder(conn)
        weakref.finalize(holder, conn.close)
        with self._conns_lock:
            self._conns.add(holder)
        self._local.holder = holder
        return conn

    def _get_conn(self):
        holder = getattr(self._local, 'holder', None)
        if holder is not None:
            try:
                # total_changes raises ProgrammingError when Store.close() closed this connection.
                holder.conn.total_changes
                return holder.conn
            except sqlite3.ProgrammingError:
                self._local.holder = None
        return self._open_conn()

    @contextmanager
    def _connect(self):
        conn = self._get_conn()
        with conn:
            yield conn

    def close(self):
        """Close all open thread-local SQLite connections."""
        self._local.holder = None
        _close_holders(self._conns, self._conns_lock)

    def _init_db(self):
        with self._connect() as conn:
            # WAL mode and the schema persist in the database file, so each database runs the setup once.
            if conn.execute('PRAGMA user_version').fetchone()[0] >= SCHEMA_VERSION:
                return
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    ttl REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS history (
                    video_id TEXT PRIMARY KEY,
                    track_json TEXT NOT NULL,
                    play_count INTEGER NOT NULL DEFAULT 1,
                    last_played REAL NOT NULL,
                    position REAL NOT NULL DEFAULT 0,
                    duration REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_history_last_played
                    ON history(last_played DESC);
                CREATE INDEX IF NOT EXISTS idx_history_play_count
                    ON history(play_count DESC, last_played DESC);

                CREATE TABLE IF NOT EXISTS favorites (
                    video_id TEXT PRIMARY KEY,
                    track_json TEXT NOT NULL,
                    added_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_favorites_added
                    ON favorites(added_at DESC);

                CREATE TABLE IF NOT EXISTS local_playlists (
                    playlist_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    thumbnail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_playlist_items (
                    playlist_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    track_json TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    added_at REAL NOT NULL,
                    PRIMARY KEY (playlist_id, video_id),
                    FOREIGN KEY (playlist_id) REFERENCES local_playlists(playlist_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS video_map (
                    audio_id TEXT PRIMARY KEY,
                    music_video_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lyrics_cache (
                    cache_key TEXT PRIMARY KEY,
                    synced_lrc TEXT NOT NULL DEFAULT '',
                    plain_lyrics TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS searches (
                    query TEXT PRIMARY KEY,
                    last_used REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );
                """
            )
            conn.execute('PRAGMA user_version = %d' % SCHEMA_VERSION)

    # --- Key-Value ---

    def get_kv(self, key, default=None):
        with self._connect() as conn:
            row = conn.execute('SELECT value_json FROM kv WHERE key = ?', (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row['value_json'])
        except ValueError:
            return default

    def set_kv(self, key, value):
        payload = _json_dumps(value)
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO kv(key, value_json) VALUES (?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json',
                (key, payload),
            )
        self._kv_version += 1

    def delete_kv(self, key):
        with self._connect() as conn:
            conn.execute('DELETE FROM kv WHERE key = ?', (key,))
        self._kv_version += 1

    # --- OAuth Credentials (0600 private file, outside SQLite cache) ---

    def load_oauth(self):
        try:
            st = os.stat(self.creds_path)
        except OSError:
            with self._oauth_lock:
                if self._oauth_stat is not None or self._oauth_cache is not None:
                    self._oauth_stat = None
                    self._oauth_cache = None
                    self._oauth_version += 1
            return {}
        sig = (st.st_mtime_ns, st.st_size)
        with self._oauth_lock:
            if self._oauth_stat == sig and self._oauth_cache is not None:
                return dict(self._oauth_cache)
        try:
            with open(self.creds_path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
            parsed = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
        with self._oauth_lock:
            self._oauth_stat = sig
            self._oauth_cache = dict(parsed)
            self._oauth_version += 1
        return dict(parsed)

    def save_oauth(self, data):
        clean = dict(data or {})
        payload = json.dumps(clean, sort_keys=True, separators=_JSON_SEP)
        fd, tmp_path = tempfile.mkstemp(prefix='.oauth-', dir=self.profile_dir)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
            os.replace(tmp_path, self.creds_path)
            os.chmod(self.creds_path, 0o600)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        try:
            st = os.stat(self.creds_path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        with self._oauth_lock:
            self._oauth_stat = sig
            self._oauth_cache = clean if sig is not None else None
            self._oauth_version += 1

    def clear_oauth(self):
        if os.path.exists(self.creds_path):
            os.unlink(self.creds_path)
        with self._oauth_lock:
            self._oauth_stat = None
            self._oauth_cache = None
            self._oauth_version += 1

    def has_oauth_tokens(self):
        data = self.load_oauth()
        return bool(data.get('access_token') or data.get('refresh_token'))

    # --- Metadata Cache ---

    def cache_get(self, key, now=None):
        val, is_fresh = self.cache_get_stale(key, now=now)
        return val if is_fresh else None

    def cache_get_stale(self, key, now=None, max_stale=None):
        """Return (value, is_fresh) for a cached key, keeping expired values for stale-while-revalidate.

        With max_stale, a value expired for longer than max_stale seconds returns (None, False).
        """
        ts = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                'SELECT value_json, updated_at, ttl FROM cache WHERE key = ?',
                (key,),
            ).fetchone()
        if row is None:
            return None, False
        age = ts - row['updated_at']
        is_fresh = (row['ttl'] <= 0) or (age <= row['ttl'])
        if not is_fresh and max_stale is not None and age > row['ttl'] + max_stale:
            return None, False
        raw_json = row['value_json']
        try:
            value = json.loads(raw_json)
        except ValueError:
            return None, False
        return value, is_fresh

    def cache_set(self, key, value, ttl=900, now=None):
        """Store a cache value; return False when the stored row already holds the same JSON (only TTL refreshes)."""
        ts = time.time() if now is None else now
        payload = _json_dumps(value)
        with self._connect() as conn:
            # Compare against the row in SQLite inside the write transaction, so a write from another process is never skipped.
            cur = conn.execute(
                'UPDATE cache SET updated_at = ?, ttl = ? WHERE key = ? AND value_json = ?',
                (ts, float(ttl), key, payload),
            )
            if cur.rowcount > 0:
                return False
            conn.execute(
                'INSERT INTO cache(key, value_json, updated_at, ttl) VALUES (?, ?, ?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, '
                'updated_at = excluded.updated_at, ttl = excluded.ttl',
                (key, payload, ts, float(ttl)),
            )
        return True

    def cache_delete(self, prefix=''):
        with self._connect() as conn:
            if prefix:
                conn.execute('DELETE FROM cache WHERE key LIKE ?', (prefix + '%',))
            else:
                conn.execute('DELETE FROM cache')

    def cache_prune(self, now=None):
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM cache WHERE ttl > 0 AND (? - updated_at) > ttl "
                "AND key NOT LIKE 'lib:%' "
                "AND NOT ("
                "  (key LIKE 'playlist:%' OR key LIKE 'album:%' OR key LIKE 'artist:%') "
                "  AND (? - updated_at) <= ?"
                ")",
                (ts, ts, float(STALE_CATALOG_MAX_AGE)),
            )

    # --- Local Listen History & Listen Again ---

    def record_play(self, track, position=0.0, duration=0.0, increment=True, now=None):
        norm = normalize_track(track)
        if norm is None:
            return None
        ts = time.time() if now is None else now
        vid = norm['video_id']
        dur = float(duration or norm['duration'] or 0)
        pos = max(0.0, float(position or 0))
        payload = _json_dumps(norm)
        with self._connect() as conn:
            existing = conn.execute(
                'SELECT play_count FROM history WHERE video_id = ?',
                (vid,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    'INSERT INTO history(video_id, track_json, play_count, last_played, position, duration) '
                    'VALUES (?, ?, 1, ?, ?, ?)',
                    (vid, payload, ts, pos, dur),
                )
                conn.execute(
                    'DELETE FROM history WHERE video_id NOT IN '
                    '(SELECT video_id FROM history ORDER BY last_played DESC LIMIT ?)',
                    (MAX_HISTORY,),
                )
            else:
                count = existing['play_count'] + (1 if increment else 0)
                conn.execute(
                    'UPDATE history SET track_json = ?, play_count = ?, last_played = ?, '
                    'position = ?, duration = ? WHERE video_id = ?',
                    (payload, count, ts, pos, dur, vid),
                )
        return norm

    def get_history(self, limit=100):
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT track_json, play_count, last_played, position, duration '
                'FROM history ORDER BY last_played DESC LIMIT ?',
                (int(limit),),
            ).fetchall()
        items = []
        for row in rows:
            try:
                item = json.loads(row['track_json'])
                item['play_count'] = row['play_count']
                item['last_played'] = row['last_played']
                item['resume_position'] = row['position']
                items.append(item)
            except ValueError:
                continue
        return items

    def get_listen_again(self, limit=40):
        """Return tracks ranked by play frequency and recency for Home."""
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT track_json, play_count, last_played '
                'FROM history ORDER BY play_count DESC, last_played DESC LIMIT ?',
                (int(limit),),
            ).fetchall()
        items = []
        for row in rows:
            try:
                item = json.loads(row['track_json'])
                item['play_count'] = row['play_count']
                items.append(item)
            except ValueError:
                continue
        return items

    def remove_history(self, video_id):
        with self._connect() as conn:
            conn.execute('DELETE FROM history WHERE video_id = ?', (video_id,))

    def clear_history(self):
        with self._connect() as conn:
            conn.execute('DELETE FROM history')

    # --- Local Favorites ---

    def add_favorite(self, track, now=None):
        norm = normalize_track(track)
        if norm is None:
            return False
        ts = time.time() if now is None else now
        payload = _json_dumps(norm)
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO favorites(video_id, track_json, added_at) VALUES (?, ?, ?) '
                'ON CONFLICT(video_id) DO UPDATE SET track_json = excluded.track_json, added_at = excluded.added_at',
                (norm['video_id'], payload, ts),
            )
        return True

    def remove_favorite(self, video_id):
        with self._connect() as conn:
            conn.execute('DELETE FROM favorites WHERE video_id = ?', (video_id,))

    def is_favorite(self, video_id):
        with self._connect() as conn:
            row = conn.execute('SELECT 1 FROM favorites WHERE video_id = ?', (video_id,)).fetchone()
        return row is not None

    def favorite_ids(self):
        with self._connect() as conn:
            rows = conn.execute('SELECT video_id FROM favorites').fetchall()
        return set(row['video_id'] for row in rows)

    def get_favorites(self, limit=500):
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT track_json FROM favorites ORDER BY added_at DESC LIMIT ?',
                (int(limit),),
            ).fetchall()
        out = []
        for row in rows:
            try:
                out.append(json.loads(row['track_json']))
            except ValueError:
                continue
        return out

    # --- Local Playlists ---

    def create_local_playlist(self, title, now=None):
        cleaned = str(title or '').strip()
        if not cleaned:
            raise ValueError('Playlist title is required')
        ts = time.time() if now is None else now
        pid = 'LOCAL_' + uuid.uuid4().hex[:12]
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO local_playlists(playlist_id, title, thumbnail, created_at, updated_at) '
                "VALUES (?, ?, '', ?, ?)",
                (pid, cleaned, ts, ts),
            )
        return pid

    def delete_local_playlist(self, playlist_id):
        with self._connect() as conn:
            conn.execute('DELETE FROM local_playlists WHERE playlist_id = ?', (playlist_id,))

    def list_local_playlists(self):
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT p.playlist_id, p.title, p.thumbnail, p.updated_at, '
                'COUNT(i.video_id) AS track_count '
                'FROM local_playlists p '
                'LEFT JOIN local_playlist_items i ON i.playlist_id = p.playlist_id '
                'GROUP BY p.playlist_id ORDER BY p.updated_at DESC'
            ).fetchall()
        return [
            {
                'type': 'playlist',
                'id': row['playlist_id'],
                'title': row['title'],
                'subtitle': 'Local Playlist',
                'thumbnail': row['thumbnail'],
                'fanart': row['thumbnail'],
                'track_count': row['track_count'],
                'is_local': True,
            }
            for row in rows
        ]

    def add_to_local_playlist(self, playlist_id, track, now=None):
        norm = normalize_track(track)
        if norm is None:
            return False
        ts = time.time() if now is None else now
        payload = _json_dumps(norm)
        with self._connect() as conn:
            pos_row = conn.execute(
                'SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM local_playlist_items WHERE playlist_id = ?',
                (playlist_id,),
            ).fetchone()
            next_pos = pos_row['next_pos'] if pos_row else 0
            conn.execute(
                'INSERT INTO local_playlist_items(playlist_id, video_id, track_json, position, added_at) '
                'VALUES (?, ?, ?, ?, ?) '
                'ON CONFLICT(playlist_id, video_id) DO UPDATE SET track_json = excluded.track_json',
                (playlist_id, norm['video_id'], payload, next_pos, ts),
            )
            conn.execute(
                'UPDATE local_playlists SET updated_at = ?, '
                "thumbnail = CASE WHEN thumbnail = '' THEN ? ELSE thumbnail END "
                'WHERE playlist_id = ?',
                (ts, norm['thumbnail'], playlist_id),
            )
        return True

    def remove_from_local_playlist(self, playlist_id, video_id):
        with self._connect() as conn:
            conn.execute(
                'DELETE FROM local_playlist_items WHERE playlist_id = ? AND video_id = ?',
                (playlist_id, video_id),
            )

    def get_local_playlist_items(self, playlist_id):
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT track_json FROM local_playlist_items WHERE playlist_id = ? ORDER BY position ASC',
                (playlist_id,),
            ).fetchall()
        out = []
        for row in rows:
            try:
                out.append(json.loads(row['track_json']))
            except ValueError:
                continue
        return out

    # --- Audio <-> Music Video Mapping Cache ---

    def get_music_video_id(self, audio_id, ttl=7 * 86400, now=None):
        ts = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                'SELECT music_video_id, updated_at FROM video_map WHERE audio_id = ?',
                (audio_id,),
            ).fetchone()
        if row is None or (ts - row['updated_at']) > ttl:
            return None
        return row['music_video_id']

    def set_music_video_id(self, audio_id, music_video_id, now=None):
        if not valid_video_id(audio_id):
            return
        mv = music_video_id if (music_video_id == '' or valid_video_id(music_video_id)) else ''
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO video_map(audio_id, music_video_id, updated_at) VALUES (?, ?, ?) '
                'ON CONFLICT(audio_id) DO UPDATE SET music_video_id = excluded.music_video_id, '
                'updated_at = excluded.updated_at',
                (audio_id, mv, ts),
            )

    def set_music_video_ids(self, pairs, now=None):
        """Batch-insert (audio_id, music_video_id) pairs into video_map."""
        ts = time.time() if now is None else now
        rows = [
            (audio_id, mv_id, ts)
            for audio_id, mv_id in (pairs or ())
            if valid_video_id(audio_id) and valid_video_id(mv_id) and audio_id != mv_id
        ]
        if not rows:
            return
        with self._connect() as conn:
            conn.executemany(
                'INSERT INTO video_map(audio_id, music_video_id, updated_at) VALUES (?, ?, ?) '
                'ON CONFLICT(audio_id) DO UPDATE SET music_video_id = excluded.music_video_id, '
                'updated_at = excluded.updated_at',
                rows,
            )

    # --- Lyrics Cache ---

    def get_lyrics(self, cache_key, ttl=30 * 86400, now=None):
        ts = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                'SELECT synced_lrc, plain_lyrics, updated_at FROM lyrics_cache WHERE cache_key = ?',
                (cache_key,),
            ).fetchone()
        if row is None or (ts - row['updated_at']) > ttl:
            return None
        return {'synced': row['synced_lrc'], 'plain': row['plain_lyrics']}

    def set_lyrics(self, cache_key, synced_lrc='', plain_lyrics='', now=None):
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO lyrics_cache(cache_key, synced_lrc, plain_lyrics, updated_at) VALUES (?, ?, ?, ?) '
                'ON CONFLICT(cache_key) DO UPDATE SET synced_lrc = excluded.synced_lrc, '
                'plain_lyrics = excluded.plain_lyrics, updated_at = excluded.updated_at',
                (cache_key, synced_lrc or '', plain_lyrics or '', ts),
            )

    # --- Search History ---

    def add_search(self, query, now=None):
        cleaned = str(query or '').strip()
        if not cleaned:
            return
        ts = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO searches(query, last_used) VALUES (?, ?) '
                'ON CONFLICT(query) DO UPDATE SET last_used = excluded.last_used',
                (cleaned, ts),
            )
            conn.execute(
                'DELETE FROM searches WHERE query NOT IN '
                '(SELECT query FROM searches ORDER BY last_used DESC LIMIT ?)',
                (MAX_SEARCHES,),
            )

    def get_searches(self, limit=30):
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT query FROM searches ORDER BY last_used DESC LIMIT ?',
                (int(limit),),
            ).fetchall()
        return [row['query'] for row in rows]

    def clear_searches(self):
        with self._connect() as conn:
            conn.execute('DELETE FROM searches')

    # --- Persistent Lounge Screen Identity ---

    def get_or_create_device_uuid(self):
        val = self.get_kv('device_uuid')
        if val:
            return str(val)
        val = str(uuid.uuid4())
        self.set_kv('device_uuid', val)
        return val

    def get_or_create_setup_pin(self):
        val = self.get_kv('setup_pin')
        if val:
            return str(val)
        val = uuid.uuid4().hex[:12]
        self.set_kv('setup_pin', val)
        return val
