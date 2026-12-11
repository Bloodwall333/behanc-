"""Guarded SoundCloud metadata only. Formats are never downloaded here."""
from __future__ import annotations
import argparse
import itertools
import json
import os
import re
import sys
from urllib.parse import urlsplit


def safe_detail(row):
    from .soundcloud_v62840 import track_page
    for field in ('webpage_url', 'permalink_url', 'url'):
        if page := track_page(row.get(field)):
            return page
    # yt-dlp's official SoundcloudSetIE may return numeric API references.
    # Resolve only this fixed endpoint shape inside the guarded worker, never
    # send API/CDN URLs to the queue or audio downloader.
    raw = row.get('url')
    if not isinstance(raw, str):
        return None
    try:
        p = urlsplit(raw)
        ie = str(row.get('ie_key') or '').lower()
        if (ie == 'soundcloud' and p.scheme == 'https' and
            p.hostname in {'api.soundcloud.com', 'api-v2.soundcloud.com'} and
            not p.username and not p.password and p.port in (None, 443) and
            re.fullmatch(r'/tracks/[0-9]{1,20}', p.path) and not p.query):
            return 'https://'+p.hostname+p.path
    except ValueError:
        pass
    return None


def run():
    from .network_safety import install_download_guard
    from .soundcloud_v62840 import request_url, to_track
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', required=True)
    parser.add_argument('--limit', type=int, required=True)
    parser.add_argument('--maximum', type=int, required=True)
    args = parser.parse_args()
    if not request_url(args.url) or not 1 <= args.limit <= 3:
        raise ValueError('Invalid SoundCloud request')
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass
    install_download_guard()
    from yt_dlp import YoutubeDL
    class Quiet:
        def debug(self, value): pass
        def warning(self, value): pass
        def error(self, value): pass
    opts = dict(quiet=True, no_warnings=True, logger=Quiet(),
        extract_flat='in_playlist', lazy_playlist=True, skip_download=True,
        playlistend=8, socket_timeout=7, retries=0, extractor_retries=0,
        proxy='', cachedir=False, noplaylist=False)
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(args.url, download=False)
    if not isinstance(info, dict):
        raise ValueError('Missing metadata')
    collection = info.get('entries') is not None
    rows = info.get('entries') if collection else [info]
    results = []
    used = set()
    examined = 0
    # At most 8 entries inspected and 3 detailed; provider refuses -> terminate.
    details = 0
    for row in itertools.islice(rows or [], 8):
        examined += 1
        if not isinstance(row, dict):
            continue
        candidate = row
        if not to_track(candidate, 0, args.maximum):
            detail_url = safe_detail(row)
            if not detail_url or details >= args.limit:
                continue
            details += 1
            try:
                with YoutubeDL(dict(opts, extract_flat=False, noplaylist=True)) as ydl:
                    candidate = ydl.extract_info(detail_url, download=False)
            except Exception as exc:
                # An unavailable entry must not erase already collected tracks.
                # Provider-wide denial/rate limit ends enumeration immediately.
                reason = str(exc).lower()
                if any(x in reason for x in ('http error 403', 'http error 429',
                                             'http error 401', 'http error 451')):
                    break
                continue
        track = to_track(candidate, 0, args.maximum)
        if track and track.url not in used:
            used.add(track.url)
            results.append(dict(title=track.title, artist=track.artist,
                duration=track.duration, webpage_url=track.url, thumbnail=track.thumbnail))
        if len(results) >= args.limit:
            break
    print(json.dumps(dict(title=str(info.get('title') or 'SoundCloud')[:110],
        collection=collection, entries=results, examined=examined), ensure_ascii=True))


if __name__ == '__main__':
    try:
        run()
    except Exception:
        # No provider messages, signed URLs or secrets leave this subprocess.
        print('SoundCloud metadata unavailable', file=sys.stderr)
        sys.exit(2)
