# YTM4K — YouTube Music for Kodi (`plugin.audio.ytm4k`)

Self-contained YouTube Music add-on for Kodi combining signed-out and Google TV OAuth browsing, Audio-only (PAPlayer) and 4K60 DASH Music Video playback, SponsorBlock non-music skipping, synced lyrics, a mobile-first Web-Cast remote with automatic LAN multi-room discovery, and a native DIAL + YouTube Lounge TV-code cast receiver.

## Features

- **Zero setup out of the box (Signed-out mode)**: Search, Charts, New Releases, Moods & Genres, Artist/Album/Playlist browsing, flattened deduped "All Tracks for Artist", Radio mixes, local Favorites/Playlists/History, and dynamic Home (Quick Picks + Listen Again).
- **Phone-friendly Google TV OAuth (Zero cookies)**: Scan a QR code or open Kodi's built-in `/setup` page to connect a Google Cloud *TVs and Limited Input devices* OAuth client via `google.com/device`. Unlocks Liked Songs, Cloud Playlists (read & edit), Library Albums, Library Artists/Subscriptions, and Like/Unlike writes via YouTube Data API v3 + `TVHTML5`.
- **Audio-Only & Music Video Playback**:
  - **Audio only**: Plays Opus (~165 kbps) or AAC (~131 kbps) through Kodi's PAPlayer via a local Range-capable HTTP proxy with automatic expired-URL recovery and next-track prebuffering.
  - **Music video when available / Always video**: Resolves official music videos and builds static DASH manifests for `inputstream.adaptive` (VP9 up to 4K60, HDR10 when enabled, H.264 fallback, MP4 AAC audio, no AV1) with SponsorBlock `music_offtopic` skipping.
  - **On-the-fly toggle**: Switch between Audio and Music Video from Kodi or the Web-Cast remote.
- **Web-Cast Remote & Serverless LAN Room Switcher**: Embedded mobile-first web app served directly from Kodi (`http://<kodi-ip>:8765/`) with library browse/search, live queue editing, transport/volume/scrubbing, synced lyrics (LRCLIB), URL casting, and automatic UDP discovery of other YTM4K Kodi rooms on the same network.
- **Native Mobile Casting (DIAL + YouTube Lounge)**: Advertises Kodi over SSDP/DIAL for casting directly from the official YouTube and YouTube Music phone apps and desktop browsers, and generates 12-digit "Link with TV code" pairing codes for the YouTube app.

## Fixed Plugin Routes (Widgets & Skin Hubs)

- `plugin://plugin.audio.ytm4k/home` — Quick Picks & Listen Again
- `plugin://plugin.audio.ytm4k/quick_picks` — Personalized radio picks
- `plugin://plugin.audio.ytm4k/listen_again` — Most-played local tracks
- `plugin://plugin.audio.ytm4k/liked` — Liked Songs (OAuth)
- `plugin://plugin.audio.ytm4k/playlists` — Cloud + Local Playlists
- `plugin://plugin.audio.ytm4k/albums` — Library Albums (OAuth)
- `plugin://plugin.audio.ytm4k/artists` — Library Artists & Subscriptions (OAuth)
- `plugin://plugin.audio.ytm4k/charts` — Charts & Trending
- `plugin://plugin.audio.ytm4k/moods` — Moods & Genres
- `plugin://plugin.audio.ytm4k/new_releases` — New Releases
- `plugin://plugin.audio.ytm4k/history` — Local Listen History
- `plugin://plugin.audio.ytm4k/favorites` — Local Favorites
- `plugin://plugin.audio.ytm4k/search?q=<query>` — Search

## Development & Tests

```bash
python3 -m unittest discover -s tests
git config core.hooksPath .githooks
```

GPL-2.0-only; see `LICENSE`.
