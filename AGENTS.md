# Repository Guidelines

## Project Structure & Module Organization
This repository is a self-contained pure-Python Kodi music add-on named `plugin.audio.ytm4k` (YTM4K). `addon.xml` is the manifest, `plugin.py` is the plugin entry point, and `service.py` runs the background HTTP/Web-Cast/AudioProxy/DIAL/Lounge/SponsorBlock daemon. All runtime logic lives in `resources/lib/`, static Web-Cast UI lives in `resources/web/index.html`, and offline tests live in `tests/`.

## Build, Test, and Development Commands
- `python3 -m unittest discover -s tests`: runs the offline unit test suite with zero network or Kodi runtime dependency.
- `python3 -m compileall plugin.py service.py resources/lib`: checks syntax across all runtime modules.
- `python3 .githooks/publish_check.py pre-push`: validates Primez versioning, XML, and tests.

## Coding Style & Conventions
Use Python 3 standard library only for runtime modules (zero compiled binaries, zero third-party pip packages required in Kodi). Keep Kodi imports isolated in `plugin.py`, `service.py`, and `kodi_bridge.py`. Never expose manual "Next page" pagination items in browsing views.

## Security & Configuration Tips
Store OAuth credentials only in `addon_data/plugin.audio.ytm4k/oauth_credentials.json` with mode `0600`. Never commit credentials, tokens, SQLite databases, or generated ZIPs.

## Primez Publish Rules
Pushes to `main` follow `VERSIONING.md` in `primez-x/kodi.addons`. Enable the pre-push hook with `git config core.hooksPath .githooks`.
