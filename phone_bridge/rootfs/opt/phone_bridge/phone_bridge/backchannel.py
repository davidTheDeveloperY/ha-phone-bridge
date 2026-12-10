"""Talk-back: send a call's audio to a camera's speaker over RTSP.

Cameras with two-way audio take the "backchannel" as an extra audio track of
their RTSP session (ONVIF Profile T). go2rtc offers the same on its RTSP server:
a client that opens `rtsp://go2rtc:8554/<stream>?backchannel=1` gets an extra
`a=sendonly` audio track and whatever it sends there is forwarded to the
camera. That way the camera keeps a single connection (to go2rtc).

This is a small RTSP client that does only that: DESCRIBE, SETUP of the
backchannel track over the RTSP connection itself (interleaved TCP), PLAY, and
then one RTP packet per 20 ms frame. Supported codecs: G.711 (PCMU, PCMA) and
L16, at 8 kHz (what a phone call carries) or 16 kHz (the call's audio is
doubled).

Two URL styles:
* with `backchannel=1` in the query: go2rtc;
* without it: a camera, asked with the ONVIF `Require` header.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import queue
import re
import socket
import struct
import threading
import time
from urllib.parse import unquote, urlsplit

from . import __version__
from .audio import SAMPLE_RATE, SAMPLES_PER_FRAME, redact_url

_LOG = logging.getLogger("phone_bridge.talk")

ONVIF_BACKCHANNEL = "www.onvif.org/ver20/backchannel"
_KEEPALIVE_SECONDS = 20
_QUEUE_FRAMES = 25  # half a second; older audio is dropped so speech never lags


class TalkError(RuntimeError):
    """The backchannel could not be opened or broke."""


# -- G.711 -------------------------------------------------------------------------


def _ulaw(sample: int) -> int:
    value = sample >> 2  # the 14 bits G.711 works with
    mask = 0xFF
    if value < 0:
        value, mask = -value, 0x7F
    value = min(value, 8159) + 33
    segment = value.bit_length() - 6
    if segment >= 8:
        return 0x7F ^ mask
    return ((segment << 4) | ((value >> (segment + 1)) & 0x0F)) ^ mask


def _alaw(sample: int) -> int:
    sign = 0x00 if sample < 0 else 0x80
    magnitude = min(-sample - 1 if sample < 0 else sample, 32767) >> 3
    if magnitude < 32:
        value = magnitude >> 1
    else:
        exponent = magnitude.bit_length() - 5
        value = (exponent << 4) | ((magnitude >> exponent) & 0x0F)
    return (sign | value) ^ 0x55


_TABLES: dict[str, bytes] = {}


def _table(codec: str) -> bytes:
    """Lookup table from an unsigned 16-bit sample pattern to a G.711 byte."""
    if codec not in _TABLES:
        convert = _ulaw if codec == "PCMU" else _alaw
        _TABLES[codec] = bytes(convert(value - 65536 if value >= 32768 else value) for value in range(65536))
    return _TABLES[codec]


def upsample(pcm: bytes) -> bytes:
    """8 kHz to 16 kHz: each sample, then the mean of it and the next one."""
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    out = []
    for index, sample in enumerate(samples):
        following = samples[index + 1] if index + 1 < len(samples) else sample
        out += (sample, (sample + following) // 2)
    return struct.pack(f"<{len(out)}h", *out)


def encode(pcm: bytes, codec: str) -> bytes:
    """Encode 16-bit little-endian mono PCM for an RTP payload."""
    if codec == "L16":  # network byte order
        swapped = bytearray(pcm)
        swapped[0::2], swapped[1::2] = pcm[1::2], pcm[0::2]
        return bytes(swapped)
    table = _table(codec)
    return bytes(table[value] for (value,) in struct.iter_unpack("<H", pcm))


# -- SDP ---------------------------------------------------------------------------


def find_backchannel(sdp: str) -> tuple[str, int, str, int]:
    """(control, payload type, codec, sample rate) of the track the client may send audio on."""
    sections = re.split(r"(?m)^(?=m=)", sdp)
    for section in sections[1:]:
        lines = [line.strip() for line in section.splitlines() if line.strip()]
        media = lines[0].split()
        if not media[0].startswith("m=audio") or "a=sendonly" not in lines:
            continue
        control = next((line[len("a=control:") :] for line in lines if line.startswith("a=control:")), "")
        for fmt in media[3:]:
            if not fmt.isdigit():
                continue
            payload = int(fmt)
            rtpmap = next((line for line in lines if line.startswith(f"a=rtpmap:{payload} ")), "")
            if rtpmap:
                name, _, rest = rtpmap.split(" ", 1)[1].partition("/")
                rate = rest.split("/")[0]
            else:  # static payload types
                name, rate = {0: ("PCMU", "8000"), 8: ("PCMA", "8000")}.get(payload, ("", ""))
            name = name.upper()
            if name in ("PCMU", "PCMA", "L16") and rate in (str(SAMPLE_RATE), str(SAMPLE_RATE * 2)):
                return control, payload, name, int(rate)
        offered = ", ".join(line.split(" ", 1)[1] for line in lines if line.startswith("a=rtpmap:")) or "nothing usable"
        raise TalkError(f"the talk track offers {offered}; this app can send PCMU, PCMA or L16 at 8 or 16 kHz")
    raise TalkError("the stream has no talk-back track (no two-way audio, or it is switched off for this stream)")


# -- RTSP client -------------------------------------------------------------------


class BackchannelSender(threading.Thread):
    """Opens the backchannel and sends the frames given to feed()."""

    def __init__(self, url: str, label: str = "talk"):
        super().__init__(name="talk", daemon=True)
        self.label = label
        self._url = url
        self._frames: queue.Queue = queue.Queue(maxsize=_QUEUE_FRAMES)
        self._closed = threading.Event()
        self._sock: socket.socket | None = None
        self._cseq = 0
        self._session = ""
        self._auth: dict | None = None
        self._user = self._password = ""
        self.error = ""
        self.connected = False
        self.frames_sent = 0

    # public (any thread) --------------------------------------------------

    def feed(self, pcm: bytes) -> None:
        """One 20 ms frame of the call's audio. Never blocks."""
        if self._closed.is_set():
            return
        try:
            self._frames.put_nowait(pcm)
        except queue.Full:
            try:
                self._frames.get_nowait()
                self._frames.put_nowait(pcm)
            except (queue.Empty, queue.Full):
                pass

    def close(self) -> None:
        self._closed.set()

    # thread ---------------------------------------------------------------

    def run(self) -> None:
        try:
            channel, payload, codec, rate = self._open()
            self.connected = True
            _LOG.info("Talk-back to '%s' open (%s/%d)", self.label, codec, rate)
            self._send_loop(channel, payload, codec, rate)
        except (TalkError, OSError) as err:
            if not self._closed.is_set():
                self.error = redact_url(str(err)) or err.__class__.__name__
        finally:
            self._teardown()

    def _send_loop(self, channel: int, payload: int, codec: str, rate: int) -> None:
        sock = self._sock
        assert sock is not None
        ssrc = struct.unpack(">I", os.urandom(4))[0]
        sequence = struct.unpack(">H", os.urandom(2))[0]
        timestamp = struct.unpack(">I", os.urandom(4))[0]
        next_keepalive = time.monotonic() + _KEEPALIVE_SECONDS
        double = rate == SAMPLE_RATE * 2
        ticks = SAMPLES_PER_FRAME * (2 if double else 1)
        threading.Thread(target=self._drain, name="talk-reader", daemon=True).start()
        while not self._closed.is_set():
            try:
                pcm = self._frames.get(timeout=0.5)
            except queue.Empty:
                pcm = None
            if pcm:
                body = encode(upsample(pcm) if double else pcm, codec)
                header = struct.pack(">BBHII", 0x80, payload, sequence, timestamp, ssrc)
                packet = header + body
                sock.sendall(b"$" + bytes([channel]) + struct.pack(">H", len(packet)) + packet)
                sequence = (sequence + 1) & 0xFFFF
                timestamp = (timestamp + ticks) & 0xFFFFFFFF
                self.frames_sent += 1
            if time.monotonic() >= next_keepalive:
                next_keepalive = time.monotonic() + _KEEPALIVE_SECONDS
                sock.sendall(self._request_bytes("OPTIONS", self._base))

    def _drain(self) -> None:
        """Read and drop what the server sends, and notice when it hangs up."""
        sock = self._sock
        try:
            while sock is not None and not self._closed.is_set():
                if not sock.recv(4096):
                    raise OSError("the server closed the talk-back connection")
        except OSError as err:
            if not self._closed.is_set():
                self.error = self.error or redact_url(str(err))
                self._closed.set()

    def _teardown(self) -> None:
        sock, self._sock = self._sock, None
        self._closed.set()
        if sock is None:
            return
        try:
            if self._session:
                sock.settimeout(1)
                sock.sendall(self._request_bytes("TEARDOWN", self._base))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    # RTSP -----------------------------------------------------------------

    def _open(self) -> tuple[int, int, str, int]:
        parts = urlsplit(self._url)
        if parts.scheme != "rtsp" or not parts.hostname:
            raise TalkError("talk_url must be an rtsp:// address")
        self._user, self._password = unquote(parts.username or ""), unquote(parts.password or "")
        host = parts.hostname
        netloc = f"[{host}]" if ":" in host else host
        if parts.port:
            netloc += f":{parts.port}"
        self._base = f"rtsp://{netloc}{parts.path}" + (f"?{parts.query}" if parts.query else "")
        onvif = "backchannel=1" not in parts.query.split("&")
        self._sock = socket.create_connection((host, parts.port or 554), timeout=6)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        describe_headers = {"Accept": "application/sdp"}
        if onvif:
            describe_headers["Require"] = ONVIF_BACKCHANNEL
        status, headers, body = self._call("DESCRIBE", self._base, describe_headers)
        if status != 200:
            raise TalkError(f"the stream answered {status} to DESCRIBE")
        control, payload, codec, rate = find_backchannel(body.decode("utf-8", "replace"))
        base = (headers.get("content-base") or self._base).strip()
        track = control if control.startswith("rtsp://") else base.rstrip("/") + "/" + control

        setup_headers = {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"}
        if onvif:
            setup_headers["Require"] = ONVIF_BACKCHANNEL
        status, headers, _ = self._call("SETUP", track, setup_headers)
        if status != 200:
            raise TalkError(f"the stream answered {status} to SETUP of the talk track")
        self._session = (headers.get("session") or "").split(";")[0].strip()
        match = re.search(r"interleaved=(\d+)", headers.get("transport", ""))
        channel = int(match.group(1)) if match else 0

        play_headers = {"Range": "npt=0.000-"}
        if onvif:
            play_headers["Require"] = ONVIF_BACKCHANNEL
        status, _, _ = self._call("PLAY", self._base, play_headers)
        if status != 200:
            raise TalkError(f"the stream answered {status} to PLAY")
        self._sock.settimeout(None)
        return channel, payload, codec, rate

    def _request_bytes(self, method: str, url: str, headers: dict | None = None) -> bytes:
        self._cseq += 1
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self._cseq}", f"User-Agent: PhoneBridge/{__version__}"]
        if self._session:
            lines.append(f"Session: {self._session}")
        authorization = self._authorization(method, url)
        if authorization:
            lines.append(f"Authorization: {authorization}")
        lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    def _call(self, method: str, url: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
        status, response_headers, body = self._exchange(method, url, headers)
        if status == 401 and self._user and self._auth is None:
            challenge = response_headers.get("www-authenticate", "")
            self._auth = {"scheme": challenge.split(" ", 1)[0].lower()}
            self._auth.update(dict(re.findall(r'(\w+)="([^"]*)"', challenge)))
            status, response_headers, body = self._exchange(method, url, headers)
        if status == 401:
            raise TalkError("the stream refused the user name or password of talk_url")
        return status, response_headers, body

    def _exchange(self, method: str, url: str, headers: dict | None) -> tuple[int, dict, bytes]:
        sock = self._sock
        assert sock is not None
        sock.sendall(self._request_bytes(method, url, headers))
        return self._read_response()

    def _read_response(self) -> tuple[int, dict, bytes]:
        sock = self._sock
        assert sock is not None
        data = b""
        while True:
            # Skip interleaved packets that may arrive between responses.
            while data.startswith(b"$"):
                if len(data) < 4:
                    break
                size = struct.unpack(">H", data[2:4])[0]
                if len(data) < 4 + size:
                    break
                data = data[4 + size :]
            end = data.find(b"\r\n\r\n")
            if end >= 0 and not data.startswith(b"$"):
                head = data[:end].decode("utf-8", "replace").split("\r\n")
                headers = {}
                for line in head[1:]:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
                length = int(headers.get("content-length") or 0)
                body = data[end + 4 :]
                while len(body) < length:
                    more = sock.recv(4096)
                    if not more:
                        raise TalkError("the stream closed the connection")
                    body += more
                try:
                    status = int(head[0].split()[1])
                except (IndexError, ValueError) as err:
                    raise TalkError("the stream sent an answer that is not RTSP") from err
                return status, headers, body[:length]
            more = sock.recv(4096)
            if not more:
                raise TalkError("the stream closed the connection")
            data += more

    def _authorization(self, method: str, url: str) -> str:
        if not self._auth:
            return ""
        if self._auth["scheme"] == "basic":
            return "Basic " + base64.b64encode(f"{self._user}:{self._password}".encode()).decode()
        realm, nonce = self._auth.get("realm", ""), self._auth.get("nonce", "")
        ha1 = hashlib.md5(f"{self._user}:{realm}:{self._password}".encode()).hexdigest()  # noqa: S324 - RTSP digest
        ha2 = hashlib.md5(f"{method}:{url}".encode()).hexdigest()  # noqa: S324
        response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()  # noqa: S324
        return f'Digest username="{self._user}", realm="{realm}", nonce="{nonce}", uri="{url}", response="{response}"'
