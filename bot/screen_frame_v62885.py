"""Passive, low-cost local rawvideo producer meter for the BEHANC screen call.

This is an approximate FFmpeg raw pipe throughput estimate, never WebRTC FPS.
No network calls, media deletions, native call changes, or process restarts.
"""
from __future__ import annotations

import logging
import time

LOG = logging.getLogger('media_guard.screen85')


class FrameFeedMeter:
    def __init__(self):
        self.previous = None
        self.display = 'aguardando dados do processo'
        self.fps = None
        self.low_samples = 0
        self.last_warning = 0.0

    def sample(self, telemetry, *, paused=False, progressive_buffer=None):
        if paused or not isinstance(telemetry, dict):
            self.previous = None
            self.low_samples = 0
            self.display = 'pausado' if paused else 'sem telemetria'
            return
        stream = telemetry.get('stream') or {}
        dims = stream.get('dimensions') if isinstance(stream, dict) else None
        if not isinstance(dims, (tuple, list)) or len(dims) != 3:
            self.display = 'dimensões indisponíveis'
            return
        try:
            width, height, wanted = (int(v) for v in dims)
            bytes_now = int(telemetry['ffmpeg_video_output_bytes'])
            stamp = float(telemetry['telemetry_sample_time'])
            if not (2 <= width <= 4096 and 2 <= height <= 4096 and 1 <= wanted <= 60 and bytes_now >= 0 and stamp > 0):
                raise ValueError('invalid sample')
        except (KeyError, TypeError, ValueError, OverflowError):
            self.display = 'medição indisponível'
            return
        frame_size = width * height * 3 / 2
        if self.previous is None:
            self.previous = (stamp, bytes_now)
            self.display = 'estabelecendo referência'
            return
        old_stamp, old_bytes = self.previous
        if stamp <= old_stamp:
            return  # The native worker updates its meter only once every ~12 s.
        self.previous = (stamp, bytes_now)
        delta_time = stamp - old_stamp
        delta_bytes = bytes_now - old_bytes
        if delta_time < 5 or delta_time > 90 or delta_bytes < 0:
            self.low_samples = 0
            self.display = 'reinício/intervalo não confiável'
            return
        fps = round(delta_bytes / frame_size / delta_time, 1)
        if fps < 0 or fps > 120:
            self.display = 'amostra inválida'
            return
        self.fps = fps
        self.display = f'~{fps:.1f} FPS locais / {wanted} configurados (não WebRTC)'
        self.low_samples = self.low_samples + 1 if fps < wanted * .65 else 0
        if self.low_samples < 3:
            return
        now = time.monotonic()
        if now - self.last_warning < 120:
            return
        self.last_warning = now
        capacity = telemetry.get('cpu_percent_capacity')
        if isinstance(progressive_buffer, (int, float)) and progressive_buffer < 9:
            hint = 'buffer_da_fonte'
        elif isinstance(capacity, (int, float)) and capacity > 75:
            hint = 'capacidade_cpu'
        else:
            hint = 'pipeline_local_ou_backpressure'
        LOG.warning('SCREEN85 | producer_fps_est=%.1f target=%d | cause_hint=%s | '
                    'observe FFmpeg, /callhealth and source; no automatic reconnect',
                    fps, wanted, hint)
