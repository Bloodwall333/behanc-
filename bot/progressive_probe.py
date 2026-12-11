"""Isolated, credential-free YouTube metadata extractor for progressive MP4 offers."""
from __future__ import annotations
import argparse
import json
import os
import sys
from urllib.parse import urlsplit
from .network_safety import public_https_url, install_download_guard


def choose_format(info, *, max_bytes, min_height, max_height=720):
    if not isinstance(info, dict) or info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming'):
        return None
    formats = info.get('formats') or []
    candidates = []
    for f in formats:
        if not isinstance(f, dict):
            continue
        if f.get('ext') != 'mp4' or f.get('vcodec') in ('none', None) or f.get('acodec') in ('none', None):
            continue
        if str(f.get('protocol') or '') not in ('http', 'https'):
            continue
        url = f.get('url')
        if not public_https_url(url):
            continue
        height = int(f.get('height') or 0)
        fps = float(f.get('fps') or 0)
        if not min_height <= height <= max_height or fps > 30:
            continue
        size = int(f.get('filesize') or f.get('filesize_approx') or 0)
        if size and size > max_bytes:
            continue
        candidates.append((height, int(f.get('tbr') or 0), f, size))
    if not candidates:
        return None
    height, _, item, size = max(candidates, key=lambda row:(row[0], row[1]))
    duration = int(float(info.get('duration') or 0))
    headers = item.get('http_headers') or info.get('http_headers') or {}
    permitted = {k:v for k,v in headers.items() if k.lower() in ('user-agent', 'referer') and isinstance(v, str) and len(v) <= 512}
    return {'url':item['url'], 'title':str(info.get('title') or 'YouTube video')[:150],
            'duration':duration, 'size':size, 'height':height, 'headers':permitted}


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', required=True)
    parser.add_argument('--max-bytes', type=int, required=True)
    parser.add_argument('--max-seconds', type=int, required=True)
    parser.add_argument('--min-height', type=int, default=360)
    parser.add_argument('--public-extractor', action='store_true')
    args = parser.parse_args()
    if not public_https_url(args.url) or (not args.public_extractor and (urlsplit(args.url).hostname or '').lower() not in (
            'youtube.com','www.youtube.com','m.youtube.com','music.youtube.com','youtu.be','www.youtu.be')):
        raise ValueError('Unsupported progressive source.')
    if not 14400 >= args.max_seconds > 0 or args.max_bytes <= 0:
        raise ValueError('Invalid limits.')
    install_download_guard()
    from yt_dlp import YoutubeDL
    options = {'quiet':True, 'no_warnings':True, 'noplaylist':True, 'skip_download':True,
               'socket_timeout':12, 'retries':2, 'extractor_retries':1,
               'ignoreerrors':False, 'proxy':'', 'cachedir':False,
               'http_headers':{'User-Agent':'Mozilla/5.0'}}
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(args.url, download=False)
    if not isinstance(info, dict) or info.get('_type') in ('playlist', 'multi_video'):
        print('{}', flush=True)
        return
    duration = float(info.get('duration') or 0)
    if not 0 < duration <= args.max_seconds:
        print('{}', flush=True)
        return
    chosen = choose_format(info, max_bytes=args.max_bytes, min_height=args.min_height)
    print(json.dumps(chosen or {}, ensure_ascii=True, separators=(',',':')), flush=True)

if __name__ == '__main__':
    try:
        run()
    except Exception:
        # No exception/log lines may disclose signed URLs.
        print('{}', flush=True)
