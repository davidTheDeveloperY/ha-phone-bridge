"""Audio sources for a call.

Everything a call can hear is a source that yields 20 ms frames of 8 kHz,
16-bit, mono PCM. Files, text-to-speech results and live streams are decoded by
an ffmpeg child process; short signal tones are generated here.
"""

from __future__ import annotations

import array
import logging
import math
import re
import subprocess
import threading
from collections import deque

_LOG = logging.getLogger("phone_bridge.audio")

SAMPLE_RATE = 8000
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = SAMPLES_PER_FRAME * 2

# A live stream keeps at most this many frames (0.5 s); older audio is dropped
# so the listener never falls behind the camera.
LIVE_BUFFER_FRAMES = 25
# A file is decoded ahead up to this many frames (60 s), then ffmpeg waits.
FILE_BUFFER_FRAMES = 3000

# name -> list of (frequency Hz or 0 for silence, milliseconds)
TONES: dict[str, list[tuple[int, int]]] = {
    "ready": [(660, 120), (0, 40), (880, 160)],
    "ok": [(880, 90), (0, 50), (1175, 140)],
    "error": [(330, 220), (0, 80), (262, 320)],
    "beep": [(1000, 250)],
    "alert": [(1000, 300), (0, 150), (1000, 300), (0, 150), (1000, 300), (0, 500)],
}


class Source:
    """Base class: read() returns one frame, or None when nothing is ready."""

    live = False

    def read(self) -> bytes | None:
        raise NotImplementedError

    @property
    def finished(self) -> bool:
        raise NotImplementedError

    @property
    def error(self) -> str:
        return ""

    def close(self) -> None:
        """Release resources. Safe to call more than once."""


def tone_frames(pattern: list[tuple[int, int]], volume: float = 0.35) -> list[bytes]:
    samples = array.array("h")
    amplitude = int(32767 * volume)
    for frequency, millis in pattern:
        count = SAMPLE_RATE * millis // 1000
        fade = min(40, count // 4)  # short ramp at both ends avoids clicks
        for i in range(count):
            if frequency:
                gain = min(1.0, i / fade, (count - i) / fade) if fade else 1.0
                value = amplitude * gain * math.sin(2 * math.pi * frequency * i / SAMPLE_RATE)
                samples.append(int(value))
            else:
                samples.append(0)
    while len(samples) % SAMPLES_PER_FRAME:
        samples.append(0)
    raw = samples.tobytes()
    return [raw[i : i + FRAME_BYTES] for i in range(0, len(raw), FRAME_BYTES)]


class ToneSource(Source):
    def __init__(self, name: str):
        if name not in TONES:
            raise ValueError(f"unknown tone '{name}' (available: {', '.join(sorted(TONES))})")
        self._frames = deque(tone_frames(TONES[name]))

    def read(self) -> bytes | None:
        try:
            return self._frames.popleft()
        except IndexError:
            return None

    @property
    def finished(self) -> bool:
        return not self._frames


def redact_url(text: str) -> str:
    """Hide the user name and password of any URL in a message (camera URLs carry them)."""
    return re.sub(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s]+@", r"\1***@", text)


def ffmpeg_command(source: str, live: bool) -> list[str]:
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if live:
        command += ["-fflags", "nobuffer", "-flags", "low_delay"]
        if source.startswith(("rtsp://", "rtsps://")):
            command += ["-rtsp_transport", "tcp"]
    command += [
        "-i", source,
        "-vn", "-sn", "-dn",
        "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-acodec", "pcm_s16le", "-f", "s16le",
        "pipe:1",
    ]  # fmt: skip
    return command


class FfmpegSource(Source):
    """Audio decoded by ffmpeg from a file, a URL or a live stream."""

    def __init__(self, source: str, live: bool = False, label: str = ""):
        self.live = live
        self.label = label or ("live stream" if live else "audio file")
        self._frames: deque[bytes] = deque(maxlen=LIVE_BUFFER_FRAMES if live else None)
        self._room = threading.Semaphore(FILE_BUFFER_FRAMES)
        self._eof = threading.Event()
        self._closed = False
        self._error = ""
        self.frames_read = 0
        self._process = subprocess.Popen(  # noqa: S603
            ffmpeg_command(source, live), stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        threading.Thread(target=self._pump, name="ffmpeg-reader", daemon=True).start()
        threading.Thread(target=self._watch_errors, name="ffmpeg-errors", daemon=True).start()

    def _pump(self) -> None:
        stdout = self._process.stdout
        assert stdout is not None
        try:
            while not self._closed:
                chunk = stdout.read(FRAME_BYTES)
                if not chunk:
                    break
                if len(chunk) < FRAME_BYTES:
                    chunk += b"\x00" * (FRAME_BYTES - len(chunk))
                if not self.live:
                    self._room.acquire()
                self._frames.append(chunk)
                self.frames_read += 1
        except (OSError, ValueError):
            pass
        finally:
            self._eof.set()

    def _watch_errors(self) -> None:
        stderr = self._process.stderr
        assert stderr is not None
        try:
            for raw in stderr:
                line = redact_url(raw.decode(errors="replace").strip())[:300]
                if line and not self._closed:
                    self._error = line
                    _LOG.debug("ffmpeg (%s): %s", self.label, line)
        except (OSError, ValueError):
            pass

    def read(self) -> bytes | None:
        try:
            frame = self._frames.popleft()
        except IndexError:
            return None
        if not self.live:
            self._room.release()
        return frame

    @property
    def finished(self) -> bool:
        return self._eof.is_set() and not self._frames

    @property
    def error(self) -> str:
        """ffmpeg's last message when it ended without producing any audio."""
        if self._eof.is_set() and self.frames_read == 0:
            return self._error or "no audio received"
        return ""

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._room.release()  # unblock the reader if it waits for room
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._process.kill()
        for stream in (self._process.stdout, self._process.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass


class Player:
    """Hands the current source's frames to the call, one every 20 ms.

    pull() is called from the SIP library's media thread; everything else runs
    on the main thread. Swapping the source is a single assignment, so no lock
    is needed.
    """

    def __init__(self) -> None:
        self._source: Source | None = None

    def play(self, source: Source | None) -> None:
        old, self._source = self._source, source
        if old is not None and old is not source:
            old.close()

    def stop(self) -> None:
        self.play(None)

    @property
    def source(self) -> Source | None:
        return self._source

    def pull(self) -> bytes | None:
        source = self._source
        if source is None:
            return None
        try:
            return source.read()
        except Exception:  # noqa: BLE001 - never let an error reach the media thread
            return None
