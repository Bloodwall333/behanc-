"""Network-guarded yt-dlp CLI for the music subprocesses."""
import sys
from .network_safety import install_download_guard

if __name__ == '__main__':
    install_download_guard()
    from yt_dlp import main
    main(['--ignore-config', '--proxy', '', '--hls-prefer-native',
          '--downloader', 'native', '--postprocessor-args',
          'ffmpeg_i:-protocol_whitelist file,pipe -threads 2', *sys.argv[1:]])
