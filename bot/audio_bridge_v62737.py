"""Bounded PCM continuity for Media Guard video microphone tracks.

Runs only as a dedicated child of the native AudioStream(MediaSource.SHELL).
stdout is STRICTLY 48kHz/2ch/16bit PCM; diagnostics are numeric stderr only.
Nothing here changes NTgCalls mute state, the video stream, or the MTProto session.
"""
from __future__ import annotations

import argparse
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time

RATE = 48000
CHANNELS = 2
SAMPLE_BYTES = 2
FRAME_MS = 20
FRAME_BYTES = RATE * CHANNELS * SAMPLE_BYTES * FRAME_MS // 1000  # 3840 bytes
SILENCE = b'\0' * FRAME_BYTES
# Maximum decoded audio ahead of native consumer: 1.6 seconds / 307200 bytes.
QUEUE_FRAMES = 80
# A long film cannot exhaust a lifetime budget after only two transient faults.
MAX_RESTARTS_PER_WINDOW = 2
RESTART_WINDOW_SECONDS = 300
MAX_RESTARTS_PER_PLAYBACK = 16
FATAL_UNDERFLOW_SECONDS = 12


def _decoder_cmd(args: list[str], seek_seconds: float) -> list[str]:
    """Reopen an existing local FFmpeg pipeline at an *absolute* playback offset.

    Never attempt random seek on the manifest-authorized progressive HTTP source.
    """
    command = list(args)
    if not command or os.path.basename(command[0]) != 'ffmpeg':
        raise ValueError('Expected FFmpeg PCM decoder.')
    indexes = [i for i, token in enumerate(command) if token == '-i']
    if len(indexes) != 1 or indexes[0] + 1 >= len(command):
        raise ValueError('Audio repair requires a single FFmpeg input.')
    source = command[indexes[0] + 1]
    if not os.path.isabs(source) or not os.path.isfile(source):
        raise ValueError('Audio repair is limited to local files.')
    # Original command may contain an initial -ss option. The new offset is
    # absolute relative to the media, not additive to prior seeks.
    for i in range(indexes[0] - 1, 0, -1):
        if command[i] == '-ss' and i + 1 < len(command):
            del command[i:i + 2]
            break
    idx = command.index('-i')
    command[idx:idx] = ['-ss', f'{seek_seconds:.3f}']
    return command


def _can_seek(command: list[str]) -> bool:
    indexes = [i for i, token in enumerate(command) if token == '-i']
    if len(indexes) != 1 or indexes[0] + 1 >= len(command):
        return False
    path = command[indexes[0] + 1]
    return (os.path.isabs(path) and os.path.isfile(path)
            and not path.startswith('/dev/') and os.path.getsize(path) > 0)


class AudioBridge:
    def __init__(self, command: list[str], duration: float, offset: float = 0.0):
        self.command = list(command)
        self.duration = float(duration)
        self.offset = float(offset)
        if (not 0 <= self.offset < self.duration <= 86400
                or not math.isfinite(self.duration)):
            raise ValueError('Invalid finite video duration.')
        if not self.command or os.path.basename(self.command[0]) != 'ffmpeg':
            raise ValueError('Expected FFmpeg command.')
        if self.command[-1] != 'pipe:1' or not all(v in self.command for v in ('-f','s16le','-ac','-ar')):
            raise ValueError('Only signed 16-bit PCM pipeline is supported.')
        self.can_seek = _can_seek(self.command)
        self.frames_limit = math.ceil((self.duration - self.offset) * 1000 / FRAME_MS)
        self.frames_written = 0
        self.output_frames = queue.Queue(maxsize=QUEUE_FRAMES)
        self.stopped = threading.Event()
        self.finished = threading.Event()
        self.last_decoded = time.monotonic()
        self.process = None
        self.retry_count = 0
        self.retry_window = []
        self.underrun_frames = 0
        self.eof_early = 0
        self.last_notice = 0.0
        self.underflow_since = None
        self._lock = threading.Lock()
        self.producer = threading.Thread(target=self._produce, name='mg37-pcm-source', daemon=True)

    def _notice(self, status):
        now = time.monotonic()
        if now-self.last_notice < 4:
            return
        self.last_notice = now
        # Never print decoder commands, paths, session identifiers, or tokens.
        print(f'MG37 AUDIO | {status} | underflow={self.underrun_frames} '
              f'| restarts={self.retry_count} | frames={self.frames_written}',
              file=sys.stderr, flush=True)

    def _spawn(self, command):
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, close_fds=True, bufsize=FRAME_BYTES * 4)

    def _restart_allowed(self):
        now = time.monotonic()
        self.retry_window = [t for t in self.retry_window
                             if now - t < RESTART_WINDOW_SECONDS]
        if (self.retry_count >= MAX_RESTARTS_PER_PLAYBACK
                or len(self.retry_window) >= MAX_RESTARTS_PER_WINDOW):
            return False
        self.retry_window.append(now)
        self.retry_count += 1
        return True

    def _produce(self):
        try:
            command = self.command
            while not self.stopped.is_set():
                proc = self._spawn(command)
                with self._lock:
                    self.process = proc
                decoded_this_run = 0
                while not self.stopped.is_set():
                    raw = proc.stdout.read(FRAME_BYTES)
                    if not raw:
                        break
                    if len(raw) < FRAME_BYTES:
                        raw += b'\0' * (FRAME_BYTES - len(raw))
                    decoded_this_run += 1
                    self.last_decoded = time.monotonic()
                    while not self.stopped.is_set():
                        try:
                            self.output_frames.put(raw, timeout=.1)
                            break
                        except queue.Full:
                            continue
                with self._lock:
                    if self.process is proc:
                        self.process = None
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill(); proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
                if self.stopped.is_set():
                    break
                # Distinguish normal EOF from an early native source close.
                remaining_frames = self.frames_limit - self.frames_written - self.output_frames.qsize()
                if remaining_frames <= 100:  # Final ~2s of clip
                    break
                self.eof_early += 1
                if not self.can_seek or not self._restart_allowed():
                    self._notice('decoder_eof_recovery_unavailable')
                    break
                # Producer may have sent a bounded queue of frames the native
                # player has not consumed yet. Resume after THAT queue to avoid
                # replaying up to 1.6 seconds of audio on every recovery.
                seek = self.offset + ((self.frames_written + self.output_frames.qsize())
                                      * FRAME_MS / 1000)
                seek = min(seek, self.duration - .001)
                try:
                    command = _decoder_cmd(self.command, seek)
                except ValueError:
                    break
                self._notice('decoder_restarting')
                # Give consumer a bounded chance to drain existing frames.
                time.sleep(.15)
        except (OSError, ValueError, BrokenPipeError):
            self._notice('decoder_error')
        finally:
            self.finished.set()

    def _restart_stuck(self, now):
        # Kill stalled local decoder ONLY after verified producer underrun.
        # The producer will reopen at the *consumer's* live playback offset.
        if (not self.can_seek or self.finished.is_set()
                or now-self.last_decoded < 4.0 or not self.output_frames.empty()
                or self.frames_written < 150):
            return
        with self._lock:
            proc = self.process
            if proc is not None and proc.poll() is None:
                self._notice('decoder_timeout_recovering')
                proc.terminate()
                # Producer's blocking read will return EOF and perform the restart.
                self.last_decoded = now

    def run(self, sink=None):
        sink = sink if sink is not None else sys.stdout.buffer
        self.producer.start()
        next_tick = time.monotonic()
        try:
            while self.frames_written < self.frames_limit and not self.stopped.is_set():
                try:
                    # A PCM frame is due every 20ms. Waiting 40ms when the
                    # queue is empty makes silence run at half speed and shifts
                    # audio/video apart throughout long broadcasts.
                    frame = self.output_frames.get(timeout=.008)
                    self.underrun_frames = 0
                    self.underflow_since = None
                except queue.Empty:
                    frame = SILENCE
                    self.underrun_frames += 1
                    now = time.monotonic()
                    if self.underflow_since is None:
                        self.underflow_since = now
                    if self.underrun_frames in (50, 250):
                        self._notice('pcm_underflow')
                    self._restart_stuck(now)
                    if (self.finished.is_set() and self.output_frames.empty()
                            and now-self.underflow_since >= FATAL_UNDERFLOW_SECONDS):
                        # EOF is an observable native audio failure, unlike
                        # several hours of fake success with silent PCM.
                        self._notice('unrecoverable_pcm_failure')
                        break
                try:
                    sink.write(frame)
                    # Native media pipe controls backpressure. Avoid per-frame flushing
                    # and cap the producer to wall-clock speed if the native reader
                    # consumes eagerly, preventing premature PCM EOF.
                except (BrokenPipeError, OSError):
                    break
                self.frames_written += 1
                next_tick += FRAME_MS / 1000.0
                now = time.monotonic()
                if next_tick > now:
                    time.sleep(next_tick - now)
                elif now - next_tick > .06:
                    # Native stalls must not be followed by a burst of stale
                    # PCM or a compressed replay; reset the pacing epoch.
                    next_tick = now
        finally:
            self.stopped.set()
            with self._lock:
                proc = self.process
                if proc is not None and proc.poll() is None:
                    proc.terminate()
            if self.producer.is_alive():
                self.producer.join(timeout=3)
            with self._lock:
                proc = self.process
                if proc is not None and proc.poll() is None:
                    proc.kill()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--' not in argv:
        raise ValueError('Missing FFmpeg delimiter.')
    delimiter = argv.index('--')
    parser = argparse.ArgumentParser(description='Private MediaGuard PCM stream')
    parser.add_argument('--duration', type=float, required=True)
    parser.add_argument('--offset', type=float, default=0)
    ns = parser.parse_args(argv[:delimiter])
    child = argv[delimiter+1:]
    bridge = AudioBridge(child, duration=ns.duration, offset=ns.offset)
    def request_stop(_signal, _frame):
        bridge.stopped.set()
        with bridge._lock:
            proc = bridge.process
            if proc is not None and proc.poll() is None:
                proc.terminate()
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    bridge.run()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('MG37 AUDIO | fatal=' + type(exc).__name__, file=sys.stderr)
        raise SystemExit(2)
