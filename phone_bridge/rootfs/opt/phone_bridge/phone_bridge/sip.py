"""SIP engine built on PJSIP's pjsua2 Python bindings.

All pjsua2 calls happen on the thread that calls poll(); other threads must go
through the bridge's work queue. The only code that runs on PJSIP's media
thread is _Port.onFrameRequested, which just pulls a frame from the Player.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import Protocol

import pjsua2 as pj

from . import __version__
from .audio import SAMPLE_RATE, Player
from .config import SUPPORTED_CODECS, Config

_LOG = logging.getLogger("phone_bridge.sip")

# Bit in DtmfEventParam.flags: the event repeats a digit that was already reported.
_DTMF_IS_UPDATE = getattr(pj, "PJMEDIA_STREAM_DTMF_IS_UPDATE", 1)


@contextlib.contextmanager
def _quiet(enabled: bool):
    """Hide what native libraries print while PJSIP starts.

    PJSIP probes for sound cards on start-up; in a container ALSA and JACK
    answer with dozens of error lines that mean nothing here.
    """
    if not enabled:
        yield
        return
    saved = [os.dup(1), os.dup(2)]
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
        os.dup2(null, 2)
        yield
    finally:
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, null):
            os.close(fd)


class Listener(Protocol):
    """What the engine reports to the bridge."""

    def on_registration(self, registered: bool, code: int, reason: str) -> None: ...
    def on_incoming(self, call: object, remote_uri: str) -> None: ...
    def on_call_state(self, call: object, state: str, code: int, reason: str) -> None: ...
    def on_dtmf(self, call: object, digit: str) -> None: ...


class _Port(pj.AudioMediaPort):
    """Feeds the Player's audio into the conference bridge."""

    def __init__(self, player: Player):
        super().__init__()
        self._player = player
        self.sink = None  # callable that takes the call's audio, one 20 ms frame at a time

    def onFrameRequested(self, frame):  # noqa: N802 - pjsua2 callback name
        data = self._player.pull()
        if data:
            frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
            frame.buf = pj.ByteVector(data)
            frame.size = len(data)

    def onFrameReceived(self, frame):  # noqa: N802 - the call's audio, when something listens
        sink = self.sink
        if sink is not None and frame.type == pj.PJMEDIA_FRAME_TYPE_AUDIO:
            sink(bytes(frame.buf))


class _Account(pj.Account):
    def __init__(self, engine: SipEngine):
        super().__init__()
        self._engine = engine

    def onRegState(self, prm):  # noqa: N802
        info = self.getInfo()
        self._engine.listener.on_registration(bool(info.regIsActive), int(prm.code), str(prm.reason))

    def onIncomingCall(self, prm):  # noqa: N802
        call = _Call(self._engine, self, prm.callId)
        self._engine.calls.add(call)
        try:
            remote = call.getInfo().remoteUri
        except pj.Error:
            remote = ""
        self._engine.listener.on_incoming(call, remote)


class _Call(pj.Call):
    def __init__(self, engine: SipEngine, account: _Account, call_id: int = pj.PJSUA_INVALID_ID):
        super().__init__(account, call_id)
        self._engine = engine
        self._saw_dtmf_event = False
        self.audio = None  # the call's audio media once it is active

    def onCallState(self, prm):  # noqa: N802
        info = self.getInfo()
        code, reason = int(info.lastStatusCode), str(info.lastReason)
        if info.state == pj.PJSIP_INV_STATE_EARLY:
            self._engine.listener.on_call_state(self, "ringing", code, reason)
        elif info.state == pj.PJSIP_INV_STATE_CONFIRMED:
            self._engine.listener.on_call_state(self, "answered", code, reason)
        elif info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            self._engine.listener.on_call_state(self, "ended", code, reason)
            # Deleting a call inside its own callback is not allowed; the
            # engine drops it on the next poll().
            self.audio = None
            if self._engine.capturing is self:
                self._engine.stop_capture()
            self._engine.calls.discard(self)
            self._engine.graveyard.append(self)

    def onCallMediaState(self, prm):  # noqa: N802
        info = self.getInfo()
        for index, media in enumerate(info.media):
            if media.type == pj.PJMEDIA_TYPE_AUDIO and media.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                self.audio = self.getAudioMedia(index)
                self._engine.port.startTransmit(self.audio)
                if self._engine.capturing is self:
                    self.audio.startTransmit(self._engine.port)

    def onDtmfEvent(self, prm):  # noqa: N802 - RFC 4733 and SIP INFO
        self._saw_dtmf_event = True
        if prm.flags & _DTMF_IS_UPDATE:
            return
        self._engine.listener.on_dtmf(self, str(prm.digit))

    def onDtmfDigit(self, prm):  # noqa: N802 - older callback, kept as a fallback
        if not self._saw_dtmf_event:
            self._engine.listener.on_dtmf(self, str(prm.digit))


class SipEngine:
    def __init__(self, cfg: Config, player: Player, listener: Listener):
        self.cfg = cfg
        self.player = player
        self.listener = listener
        self.calls: set[_Call] = set()
        self.graveyard: list[_Call] = []
        self.endpoint: pj.Endpoint | None = None
        self.account: _Account | None = None
        self.port: _Port | None = None
        self.capturing: _Call | None = None  # the call whose audio goes to port.sink

    # -- lifecycle -------------------------------------------------------

    def start(self, local_ip: str) -> None:
        cfg = self.cfg
        debug = cfg.log_level == "debug"
        self.endpoint = endpoint = pj.Endpoint()
        with _quiet(not debug):
            endpoint.libCreate()
        ep_cfg = pj.EpConfig()
        ep_cfg.uaConfig.threadCnt = 0
        ep_cfg.uaConfig.mainThreadOnly = True
        ep_cfg.uaConfig.maxCalls = 4
        ep_cfg.uaConfig.userAgent = f"HomeAssistant-PhoneBridge/{__version__}"
        ep_cfg.medConfig.clockRate = SAMPLE_RATE
        ep_cfg.medConfig.sndClockRate = SAMPLE_RATE
        ep_cfg.medConfig.channelCount = 1
        ep_cfg.medConfig.audioFramePtime = 20
        ep_cfg.medConfig.noVad = True  # keep RTP flowing during silence
        ep_cfg.medConfig.ecTailLen = 0
        ep_cfg.logConfig.level = 4 if debug else 1
        ep_cfg.logConfig.consoleLevel = 4 if debug else 1
        with _quiet(not debug):
            endpoint.libInit(ep_cfg)
            endpoint.audDevManager().setNullDev()

        transport = pj.TransportConfig()
        transport.port = cfg.sip.local_port
        transport.boundAddress = local_ip
        if cfg.sip.public_address:
            transport.publicAddress = cfg.sip.public_address
        kind = pj.PJSIP_TRANSPORT_TCP if cfg.sip.transport == "tcp" else pj.PJSIP_TRANSPORT_UDP
        endpoint.transportCreate(kind, transport)
        endpoint.libStart()

        for codec in endpoint.codecEnum2():
            endpoint.codecSetPriority(codec.codecId, 0)
        for position, name in enumerate(cfg.codecs):
            endpoint.codecSetPriority(SUPPORTED_CODECS[name], 255 - position)

        fmt = pj.MediaFormatAudio()
        fmt.type = pj.PJMEDIA_TYPE_AUDIO
        fmt.id = pj.PJMEDIA_FORMAT_PCM
        fmt.clockRate = SAMPLE_RATE
        fmt.channelCount = 1
        fmt.bitsPerSample = 16
        fmt.frameTimeUsec = 20000
        self.port = _Port(self.player)
        self.port.createPort("phone-bridge", fmt)

        acc = pj.AccountConfig()
        acc.idUri = f'"{cfg.sip.display_name}" <sip:{cfg.sip.username}@{cfg.sip.server}>'
        acc.regConfig.registrarUri = f"sip:{cfg.sip.server}{self._uri_suffix}"
        acc.regConfig.registerOnAdd = cfg.sip.register
        acc.regConfig.timeoutSec = cfg.sip.register_interval
        acc.regConfig.retryIntervalSec = 30
        acc.regConfig.firstRetryIntervalSec = 5
        acc.sipConfig.authCreds.append(
            pj.AuthCredInfo("digest", "*", cfg.sip.auth_username or cfg.sip.username, 0, cfg.sip.password)
        )
        acc.mediaConfig.transportConfig.boundAddress = local_ip
        acc.mediaConfig.transportConfig.port = cfg.sip.rtp_port
        acc.mediaConfig.transportConfig.portRange = 10
        if cfg.sip.public_address:
            acc.mediaConfig.transportConfig.publicAddress = cfg.sip.public_address
        acc.videoConfig.autoTransmitOutgoing = False
        acc.videoConfig.autoShowIncoming = False
        self.account = _Account(self)
        self.account.create(acc)
        _LOG.info(
            "SIP started on %s:%s (%s), extension %s at %s, codecs %s",
            local_ip, cfg.sip.local_port, cfg.sip.transport.upper(),
            cfg.sip.username, cfg.sip.server, "/".join(cfg.codecs),
        )  # fmt: skip

    @property
    def _uri_suffix(self) -> str:
        return ";transport=tcp" if self.cfg.sip.transport == "tcp" else ""

    def poll(self, millis: int = 20) -> None:
        if self.graveyard:
            self.graveyard.clear()
        assert self.endpoint is not None
        self.endpoint.libHandleEvents(millis)

    def stop(self) -> None:
        if not self.endpoint:
            return
        try:
            self.endpoint.hangupAllCalls()
            if self.account and self.cfg.sip.register:
                try:
                    self.account.setRegistration(False)
                except pj.Error:
                    pass
            for _ in range(50):  # up to ~1 s for BYE / un-REGISTER to go out
                self.endpoint.libHandleEvents(20)
            self.calls.clear()
            self.graveyard.clear()
            if self.account:
                self.account.shutdown()
            self.account = None
            self.port = None
            self.endpoint.libDestroy()
        except pj.Error as err:
            _LOG.debug("SIP shutdown: %s", err.info())
        self.endpoint = None

    # -- calls -----------------------------------------------------------

    def make_call(self, number: str) -> object:
        assert self.account is not None
        call = _Call(self, self.account)
        prm = pj.CallOpParam(True)
        prm.opt.audioCount = 1
        prm.opt.videoCount = 0
        try:
            user = number.replace("#", "%23")  # '#' must be escaped in a SIP URI
            call.makeCall(f"sip:{user}@{self.cfg.sip.server}{self._uri_suffix}", prm)
        except pj.Error as err:
            raise RuntimeError(err.reason) from err
        self.calls.add(call)
        return call

    @staticmethod
    def answer(call: object, code: int = 200) -> None:
        prm = pj.CallOpParam()
        prm.statusCode = code
        try:
            call.answer(prm)  # type: ignore[attr-defined]
        except pj.Error as err:
            _LOG.warning("Could not answer the call: %s", err.reason)

    @staticmethod
    def hangup(call: object, code: int = 0) -> None:
        prm = pj.CallOpParam()
        if code:
            prm.statusCode = code
        try:
            call.hangup(prm)  # type: ignore[attr-defined]
        except pj.Error as err:
            _LOG.debug("hangup: %s", err.reason)

    def start_capture(self, call: object, sink) -> None:
        """Hand the call's incoming audio to sink(pcm), 20 ms frames of 8 kHz 16-bit mono.

        sink runs on PJSIP's media thread and must not block.
        """
        assert self.port is not None
        self.stop_capture()
        self.port.sink = sink
        self.capturing = call  # type: ignore[assignment]
        audio = getattr(call, "audio", None)
        if audio is not None:
            try:
                audio.startTransmit(self.port)
            except pj.Error as err:
                _LOG.warning("Could not capture the call's audio: %s", err.reason)

    def stop_capture(self) -> None:
        call, self.capturing = self.capturing, None
        if self.port is not None:
            self.port.sink = None
        audio = getattr(call, "audio", None)
        if audio is not None and self.port is not None and call in self.calls:
            try:
                audio.stopTransmit(self.port)
            except pj.Error:
                pass

    @staticmethod
    def send_dtmf(call: object, digits: str) -> None:
        try:
            call.dialDtmf(digits)  # type: ignore[attr-defined]
        except pj.Error as err:
            _LOG.warning("Could not send DTMF: %s", err.reason)
