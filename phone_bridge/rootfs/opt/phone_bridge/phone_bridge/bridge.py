"""Call logic: who may call, what a call plays, DTMF codes and Home Assistant events.

The bridge runs on the main thread (tick() and the SIP engine callbacks).
Slow work, such as Home Assistant API requests, runs in a small thread pool and
hands its result back through run_soon().
"""

from __future__ import annotations

import hmac
import logging
import queue
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from collections.abc import Callable

from .audio import TONES, FfmpegSource, Player, Source, ToneSource
from .config import RUN_DIR, SOUNDS_DIR, Config, ConfigError, number_from_uri
from .ha import HaError, HomeAssistant
from .log import mask_number
from .menu import MenuTree

_LOG = logging.getLogger("phone_bridge")

EVENT_CALL = "phone_bridge_call"
EVENT_DTMF = "phone_bridge_dtmf"
EVENT_PIN = "phone_bridge_pin"
EVENT_MENU = "phone_bridge_menu"

# After a menu action that sends the caller to another menu, wait this long for
# Home Assistant's spoken answer before announcing that menu.
MENU_ANNOUNCE_DELAY = 2.5

# While a PIN is being typed (to authenticate, or to set a new one) a pause this
# long ends the entry, even when dtmf_timeout is shorter.
PIN_ENTRY_PAUSE = 4

MAX_PIN_FAILURES = 3
STREAM_RETRIES = 5
BLOCK_RECHECK_SECONDS = 30
_SIP_REASONS = {486: "busy", 600: "busy", 603: "declined", 480: "no_answer", 408: "no_answer", 487: "cancelled"}


class CommandError(ValueError):
    """A command from Home Assistant cannot be carried out."""


# -- steps: the things a call can play -----------------------------------------


class Step:
    label = "step"

    def start(self, bridge: Bridge) -> None:
        """Begin the step (main thread)."""

    def done(self, bridge: Bridge, now: float) -> bool:
        raise NotImplementedError

    def close(self, bridge: Bridge) -> None:
        """Release what the step holds. Called once, when it ends or is replaced."""


class ToneStep(Step):
    def __init__(self, name: str):
        if name not in TONES:
            raise CommandError(f"unknown tone '{name}' (available: {', '.join(sorted(TONES))})")
        self.name = name
        self.label = f"tone {name}"
        self._source: Source | None = None

    def start(self, bridge: Bridge) -> None:
        self._source = ToneSource(self.name)
        bridge.player.play(self._source)

    def done(self, bridge: Bridge, now: float) -> bool:
        return self._source is None or self._source.finished


def sound_path(file: str, sounds_dir: Path = SOUNDS_DIR) -> Path:
    """Path of a file in the app's sounds folder; nothing outside it is allowed."""
    path = (sounds_dir / str(file)).resolve()
    if sounds_dir.resolve() not in path.parents or not path.is_file():
        raise CommandError(f"sound file '{file}' not found in the app's sounds folder")
    return path


class PlayStep(Step):
    def __init__(self, file: str, sounds_dir: Path = SOUNDS_DIR):
        path = sound_path(file, sounds_dir)
        self.path = path
        self.label = f"play {path.name}"
        self._source: Source | None = None

    def start(self, bridge: Bridge) -> None:
        self._source = bridge.make_source(str(self.path), False, self.label)
        bridge.player.play(self._source)

    def done(self, bridge: Bridge, now: float) -> bool:
        source = self._source
        if source is None or not source.finished:
            return source is None
        if source.error:
            _LOG.warning("Could not play %s: %s", self.path.name, source.error)
        return True


class PromptStep(Step):
    """A built-in prompt of an incoming call: the sound file named in the options,
    or a tone when none is set. It stops as soon as the caller presses a key."""

    interruptible = True

    def __init__(self, file: str, tone: str, menu_announcement: bool = False):
        self.file, self.tone = file, tone
        self.menu_announcement = menu_announcement
        self.label = f"prompt {file or tone}"
        self._source: Source | None = None

    def start(self, bridge: Bridge) -> None:
        if self.file:
            try:
                self._source = bridge.make_source(str(sound_path(self.file)), False, self.label)
            except CommandError:
                _LOG.warning("Prompt file '%s' is not in the sounds folder; playing a tone instead", self.file)
        if self._source is None:
            self._source = ToneSource(self.tone)
        bridge.player.play(self._source)

    def done(self, bridge: Bridge, now: float) -> bool:
        return self._source is None or self._source.finished


class SayStep(Step):
    def __init__(self, message: str, engine: str, language: str, repeat: int = 1):
        message = str(message or "").strip()
        if not message:
            raise CommandError("say: the message is empty")
        if not engine:
            raise CommandError("say: no text-to-speech engine (set tts_engine in the app options)")
        self.message, self.engine, self.language = message[:1000], engine, language
        self.repeat = max(1, min(int(repeat), 10))
        self.label = "say"
        self._path: Path | None = None
        self._failed = False
        self._source: Source | None = None
        self._next_at = 0.0

    def start(self, bridge: Bridge) -> None:
        def fetch() -> None:
            try:
                path = bridge.ha.tts_audio(self.engine, self.message, self.language, RUN_DIR / "tts")
            except HaError as err:
                _LOG.warning("Text-to-speech failed: %s", err)
                bridge.run_soon(lambda: setattr(self, "_failed", True))
                return
            bridge.run_soon(lambda: setattr(self, "_path", path))

        bridge.background(fetch)

    def done(self, bridge: Bridge, now: float) -> bool:
        if self._failed:
            return True
        if self._path is None:
            return False
        if self._source is None:
            if now < self._next_at:
                return False
            self._source = bridge.make_source(str(self._path), False, self.label)
            bridge.player.play(self._source)
            self.repeat -= 1
            return False
        if not self._source.finished:
            return False
        if self._source.error:
            _LOG.warning("Could not play the spoken message: %s", self._source.error)
            return True
        if self.repeat > 0:
            self._source, self._next_at = None, now + 0.7
            return False
        return True


class StreamStep(Step):
    stoppable = True  # the caller ends it with *

    def __init__(self, cfg: Config, name: str, duration: float | None = None):
        stream = cfg.stream(name)
        if stream is None:
            known = ", ".join(s.name for s in cfg.streams) or "none configured"
            raise CommandError(f"unknown stream '{name}' (streams in the app options: {known})")
        self.name, self._url = stream.name, stream.url
        self.duration = float(duration) if duration else None
        self.label = f"stream {stream.name}"
        self._source: Source | None = None
        self._ends_at: float | None = None
        self._failures = 0
        self._retry_at = 0.0

    def _open(self, bridge: Bridge) -> None:
        self._source = bridge.make_source(self._url, True, self.label)
        bridge.player.play(self._source)

    def start(self, bridge: Bridge) -> None:
        self._open(bridge)

    def done(self, bridge: Bridge, now: float) -> bool:
        if self._ends_at is None and self.duration:
            self._ends_at = now + self.duration
        if self._ends_at is not None and now >= self._ends_at:
            return True
        source = self._source
        if source is None:
            if now >= self._retry_at:
                self._open(bridge)
            return False
        if not source.finished:
            if getattr(source, "frames_read", 1) > 50:
                self._failures = 0  # audio is flowing
            return False
        self._failures += 1
        _LOG.warning(
            "Stream '%s' stopped (%s), attempt %d of %d",
            self.name, source.error or "ended", self._failures, STREAM_RETRIES,
        )  # fmt: skip
        if self._failures >= STREAM_RETRIES:
            bridge.player.play(ToneSource("error"))
            return True
        bridge.player.stop()
        self._source, self._retry_at = None, now + 2
        return False


class TalkStep(StreamStep):
    """Two-way audio with a camera: the caller hears the stream and what the
    caller says goes to the camera's speaker (the stream's talk_url)."""

    def __init__(self, cfg: Config, name: str, duration: float | None = None):
        super().__init__(cfg, name, duration)
        stream = cfg.stream(name)
        if stream is None or not stream.talk_url:
            raise CommandError(f"stream '{name}' has no talk_url in the app options")
        self._talk_url = stream.talk_url
        self.label = f"talk {stream.name}"
        self._talker = None
        self._reported = False

    def start(self, bridge: Bridge) -> None:
        super().start(bridge)
        self._talker = bridge.start_talk(self._talk_url, self.name)

    def done(self, bridge: Bridge, now: float) -> bool:
        talker = self._talker
        if talker is not None and talker.error and not self._reported:
            # Keep the listening half; say once why speaking does not work.
            self._reported = True
            _LOG.warning("Talk-back to '%s' is not available: %s", self.name, talker.error)
            bridge.stop_talk(talker)
        return super().done(bridge, now)

    def close(self, bridge: Bridge) -> None:
        talker, self._talker = self._talker, None
        if talker is not None:
            bridge.stop_talk(talker)


class WaitStep(Step):
    def __init__(self, seconds: float):
        self.seconds = max(0.0, min(float(seconds), 600.0))
        self.label = f"wait {self.seconds:g}s"
        self._until: float | None = None

    def done(self, bridge: Bridge, now: float) -> bool:
        if self._until is None:
            self._until = now + self.seconds
        return now >= self._until


class HangupStep(Step):
    label = "hangup"

    def done(self, bridge: Bridge, now: float) -> bool:
        bridge.end_call("completed")
        return True


class SetPinStep(Step):
    """Lets the person on the call choose the PIN on the keypad.

    The PIN is typed twice. Its digits are never logged and never sent to Home
    Assistant as an event; the only place they go is the app's own options
    (through the Supervisor). Prompts are optional sound files; without them
    short tones are used.
    """

    label = "set pin"
    PROMPTS = {"enter": "ready", "again": "beep", "saved": "ok", "mismatch": "error", "invalid": "error"}
    MAX_ATTEMPTS = 3
    WAIT_FOR_INPUT = 45

    def __init__(self, cfg: Config, prompts: object = None, sounds_dir: Path = SOUNDS_DIR):
        prompts = prompts if isinstance(prompts, dict) else {}
        unknown = set(prompts) - set(self.PROMPTS)
        if unknown:
            raise CommandError(f"set_pin: unknown prompt {sorted(unknown)} (use {', '.join(self.PROMPTS)})")
        self._files = {key: sound_path(str(file), sounds_dir) for key, file in prompts.items()}
        self._pause = max(cfg.dtmf_timeout, PIN_ENTRY_PAUSE)
        self._phase = "enter"  # enter | again | saving | closing
        self._buffer = ""
        self._first = ""
        self._pin = ""
        self._attempts = 0
        self._last_input = 0.0
        self._phase_started = 0.0
        self._saved: bool | None = None
        self._session: Session | None = None
        self.result = ""

    # -- helpers ---------------------------------------------------------

    def _prompt(self, bridge: Bridge, key: str) -> None:
        if key in self._files:
            bridge.player.play(bridge.make_source(str(self._files[key]), False, f"pin prompt {key}"))
        else:
            bridge.player.play(ToneSource(self.PROMPTS[key]))
        self._phase_started = bridge.clock()

    def _finish(self, bridge: Bridge, result: str) -> None:
        self.result = result
        self._buffer = self._first = self._pin = ""
        self._phase = "closing"
        session = self._session
        if result == "saved":
            self._prompt(bridge, "saved")
            _LOG.info("New PIN saved (set on the phone by %s)", session.who if session else "?")
        else:
            bridge.player.play(ToneSource("error"))
            _LOG.warning("PIN was not changed: %s", result)
        if session is not None:
            bridge.pin_event(session, result)

    def abort(self, bridge: Bridge) -> None:
        """The call ended or another command took over before the PIN was saved."""
        if self._phase != "closing" and self._session is not None:
            self._buffer = self._first = self._pin = ""
            self._phase = "closing"
            self.result = "aborted"
            _LOG.info("PIN setup stopped before it finished")
            bridge.pin_event(self._session, "aborted")
        if self._session is not None:
            self._session.capture = None

    def _entry_done(self, bridge: Bridge) -> None:
        entry, self._buffer = self._buffer, ""
        if self._phase == "enter":
            if not (entry.isdigit() and 4 <= len(entry) <= 12):
                self._retry(bridge, "invalid")
                return
            self._first = entry
            self._phase = "again"
            self._prompt(bridge, "again")
        elif self._phase == "again":
            if not hmac.compare_digest(entry.encode(), self._first.encode()):
                self._first = ""
                self._retry(bridge, "mismatch")
                return
            self._first, self._pin = "", entry
            self._phase = "saving"
            pin = entry

            def save() -> None:
                try:
                    bridge.ha.save_app_option("pin", pin)
                    ok = True
                except HaError as err:
                    _LOG.warning("Could not save the new PIN: %s", err)
                    ok = False
                bridge.run_soon(lambda: setattr(self, "_saved", ok))

            bridge.background(save)

    def _retry(self, bridge: Bridge, prompt: str) -> None:
        self._attempts += 1
        if self._attempts >= self.MAX_ATTEMPTS:
            self._finish(bridge, "failed")
            return
        self._phase = "enter"
        self._prompt(bridge, prompt)

    # -- step interface --------------------------------------------------

    def start(self, bridge: Bridge) -> None:
        self._session = bridge.session
        if self._session is None:
            return
        self._session.capture = self
        self._session.digits = ""
        _LOG.info("PIN setup started on the call with %s", self._session.who)
        self._prompt(bridge, "enter")

    def digit(self, bridge: Bridge, digit: str, now: float) -> None:
        """A key pressed while this step owns the keypad. Never logged."""
        if self._phase not in ("enter", "again"):
            return
        if digit == "#":
            if self._buffer:
                self._entry_done(bridge)
        elif digit == "*":
            self._buffer = ""
        elif digit.isdigit():
            if not self._buffer:
                bridge.player.stop()  # typing may start while the prompt still plays
            self._buffer = (self._buffer + digit)[:16]
            self._last_input = now

    def done(self, bridge: Bridge, now: float) -> bool:
        if self._session is None:
            return True
        if self._phase in ("enter", "again"):
            if self._buffer:
                if now - self._last_input >= self._pause:
                    self._entry_done(bridge)
            elif now - self._phase_started > self.WAIT_FOR_INPUT:
                self._finish(bridge, "timeout")
            return False
        if self._phase == "saving":
            if self._saved is None:
                return False
            if self._saved:
                bridge.cfg = replace(bridge.cfg, pin=self._pin)
                self._finish(bridge, "saved")
            else:
                self._finish(bridge, "failed")
            return False
        source = bridge.player.source
        if source is not None and not source.finished:
            return False
        self._session.capture = None
        return True


def parse_steps(cfg: Config, command: dict) -> list[Step]:
    """Build the list of steps a command asks for."""
    raw_steps = command.get("steps")
    if raw_steps is None:
        raw_steps = []
        for key in ("tone", "play", "say", "stream", "talk"):
            if command.get(key) not in (None, ""):
                step = {key: command[key]}
                for extra in ("language", "tts_engine", "repeat", "duration"):
                    if extra in command:
                        step[extra] = command[extra]
                raw_steps.append(step)
        if command.get("message") and "say" not in command:
            raw_steps.append(
                {
                    **{k: command[k] for k in ("language", "tts_engine", "repeat") if k in command},
                    "say": command["message"],
                }
            )
    if not isinstance(raw_steps, list):
        raise CommandError("steps must be a list")
    steps: list[Step] = []
    for raw in raw_steps:
        if not isinstance(raw, dict):
            raise CommandError("each step must be a mapping such as {say: 'hello'}")
        try:
            if "tone" in raw:
                steps.append(ToneStep(str(raw["tone"])))
            elif "play" in raw:
                steps.append(PlayStep(str(raw["play"])))
            elif "say" in raw:
                steps.append(
                    SayStep(
                        raw["say"],
                        str(raw.get("tts_engine") or cfg.tts_engine),
                        str(raw.get("language") or cfg.tts_language),
                        int(raw.get("repeat", 1)),
                    )
                )
            elif "stream" in raw:
                steps.append(StreamStep(cfg, str(raw["stream"]), raw.get("duration")))
            elif "talk" in raw:
                steps.append(TalkStep(cfg, str(raw["talk"]), raw.get("duration")))
            elif "wait" in raw:
                steps.append(WaitStep(float(raw["wait"])))
            elif "hangup" in raw:
                steps.append(HangupStep())
            elif "set_pin" in raw:
                steps.append(SetPinStep(cfg, raw["set_pin"]))
            else:
                raise CommandError(
                    f"unknown step {sorted(raw)} (use tone, play, say, stream, talk, wait, set_pin or hangup)"
                )
        except (TypeError, ValueError) as err:
            if isinstance(err, CommandError):
                raise
            raise CommandError(f"invalid step {raw}: {err}") from err
    return steps


def _default_talker(url: str, label: str):
    from .backchannel import BackchannelSender

    sender = BackchannelSender(url, label)
    sender.start()
    return sender


# -- session ---------------------------------------------------------------------


@dataclass
class Session:
    direction: str
    number: str
    name: str
    call: object
    created: float
    state: str = "dialing"  # dialing | ringing | active
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    answered: float | None = None
    steps: deque = field(default_factory=deque)
    step: Step | None = None
    hangup_when_done: bool = False
    authenticated: bool = True
    pin_failures: int = 0
    digits: str = ""
    last_digit: float = 0.0
    last_activity: float = 0.0
    last_block_check: float = 0.0
    end_reason: str = ""
    capture: SetPinStep | None = None  # a step that owns the keypad right now
    menu: str = ""  # current menu of the phone menu tree ("" = plain codes)
    menu_stack: list = field(default_factory=list)
    announce_at: float | None = None  # when to speak the current menu, if nothing else plays
    announce_after_steps: bool = False  # speak the current menu once the current audio ends
    hangup_at: float | None = None  # end the call then, unless Home Assistant plays something first

    @property
    def who(self) -> str:
        return self.name or mask_number(self.number)


class Bridge:
    def __init__(
        self,
        cfg: Config,
        ha: HomeAssistant,
        player: Player,
        clock: Callable[[], float] = time.monotonic,
        make_source: Callable[[str, bool, str], Source] | None = None,
        background: Callable[[Callable[[], None]], None] | None = None,
        make_talker: Callable[[str, str], object] | None = None,
    ):
        self.cfg = cfg
        self.ha = ha
        self.player = player
        self.clock = clock
        self.make_source = make_source or (lambda src, live, label: FfmpegSource(src, live, label))
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bg") if background is None else None
        self.background = background or (lambda fn: self._pool.submit(self._guard, fn))  # type: ignore[union-attr]
        self.make_talker = make_talker or _default_talker
        self.engine = None  # set by the worker once SIP is up
        self.menu_tree: MenuTree | None = None  # set by the worker when a menu file is configured
        self.session: Session | None = None
        self.registered = False
        self._reg_code = 0
        self._pending_call = False
        self._work: queue.SimpleQueue = queue.SimpleQueue()
        self._outgoing_times: deque[float] = deque()
        self.on_status: Callable[[dict], None] = lambda status: None

    # -- plumbing --------------------------------------------------------

    @staticmethod
    def _guard(fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001
            _LOG.exception("Background task failed")

    def run_soon(self, fn: Callable[[], None]) -> None:
        """Run fn on the main thread at the next tick. Safe from any thread."""
        self._work.put(fn)

    def start_talk(self, url: str, label: str):
        """Send the current call's audio to a talk-back address. Returns the sender."""
        talker = self.make_talker(url, label)
        session = self.session
        if session is not None and self.engine is not None:
            self.engine.start_capture(session.call, talker.feed)
        return talker

    def stop_talk(self, talker) -> None:
        if self.engine is not None:
            self.engine.stop_capture()
        talker.close()

    def _drop_step(self, session: Session) -> None:
        """Forget the running step, letting it release what it holds."""
        step, session.step = session.step, None
        if step is not None:
            try:
                step.close(self)
            except Exception:  # noqa: BLE001
                _LOG.exception("Closing the step '%s' failed", step.label)

    def status(self) -> dict:
        session = self.session
        if session is None:
            call_state = "idle"
        elif session.state == "active":
            call_state = "in_call"
        else:
            call_state = session.state
        return {
            "registered": self.registered,
            "call_state": call_state,
            "direction": session.direction if session else "",
            "number": session.number if session else "",
            "name": session.name if session else "",
        }

    def _publish(self) -> None:
        try:
            self.on_status(self.status())
        except Exception:  # noqa: BLE001
            _LOG.exception("Status listener failed")

    def _event(self, event_type: str, data: dict) -> None:
        self.background(lambda: self.ha.fire_event(event_type, data))

    def _call_event(self, session: Session, state: str, **extra) -> None:
        data = {
            "state": state,
            "direction": session.direction,
            "number": session.number,
            "name": session.name,
            "call_id": session.id,
        }
        data.update(extra)
        self._event(EVENT_CALL, data)

    def pin_event(self, session: Session, result: str) -> None:
        """Tell Home Assistant how a PIN setup ended. Never carries the PIN."""
        self._event(
            EVENT_PIN,
            {"result": result, "direction": session.direction, "number": session.number,
             "name": session.name, "call_id": session.id},
        )  # fmt: skip

    def _refuse(self, target: str, name: str, reason: str, message: str) -> None:
        """An outgoing call that never started."""
        _LOG.warning("Call to %s not placed: %s", name or mask_number(target), message)
        self._event(
            EVENT_CALL,
            {"state": "ended", "direction": "outgoing", "number": target, "name": name,
             "call_id": "", "reason": reason, "duration": 0, "message": message},
        )  # fmt: skip

    # -- main loop -------------------------------------------------------

    def tick(self) -> None:
        while True:
            try:
                fn = self._work.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:  # noqa: BLE001
                _LOG.exception("Queued task failed")
        session = self.session
        if session is None:
            return
        now = self.clock()
        if session.state != "active":
            if session.direction == "outgoing" and now - session.created > self.cfg.ring_timeout:
                self.end_call("no_answer")
            return
        if now - (session.answered or now) > self.cfg.max_call_minutes * 60:
            _LOG.info("Call with %s reached the %d minute limit", session.who, self.cfg.max_call_minutes)
            self.end_call("max_duration")
            return
        pause = self.cfg.dtmf_timeout if session.authenticated else max(self.cfg.dtmf_timeout, PIN_ENTRY_PAUSE)
        if session.capture is None and session.digits and now - session.last_digit >= pause:
            self._code_entered(session)
        if self.cfg.block_entities and now - session.last_block_check > BLOCK_RECHECK_SECONDS:
            session.last_block_check = now
            self._recheck_block(session)
        if session.step is None and not session.steps:
            if session.hangup_at is not None and now >= session.hangup_at:
                self.end_call("completed")
                return
            if session.announce_at is not None and now >= session.announce_at and session.menu:
                self._announce_menu(session)
        self._run_steps(session, now)

    def _run_steps(self, session: Session, now: float) -> None:
        if session.step is None and session.steps:
            session.step = session.steps.popleft()
            _LOG.debug("Call %s: %s", session.id, session.step.label)
            session.step.start(self)
        if session.step is not None:
            if not session.step.done(self, now):
                return
            self._drop_step(session)
            session.last_activity = now
            if self.session is not session:
                return  # the step ended the call
            if not session.steps and session.hangup_when_done:
                self.end_call("completed")
            elif not session.steps and session.announce_after_steps and session.menu:
                self._announce_menu(session)
            return
        if now - session.last_activity > self.cfg.idle_timeout:
            _LOG.info("Call with %s idle for %d s, hanging up", session.who, self.cfg.idle_timeout)
            self.end_call("idle")

    def _recheck_block(self, session: Session) -> None:
        def check() -> None:
            blocked = self.ha.blocked_by(self.cfg.block_entities)
            if blocked:
                self.run_soon(lambda: self._end_if_current(session, "blocked", blocked))

        self.background(check)

    def _end_if_current(self, session: Session, reason: str, detail: str) -> None:
        if self.session is session:
            _LOG.info("Ending the call with %s: calls are blocked by %s", session.who, detail)
            self.end_call(reason)

    def end_call(self, reason: str) -> None:
        session = self.session
        if session is None or self.engine is None:
            return
        if not session.end_reason:
            session.end_reason = reason
        if session.capture is not None:
            session.capture.abort(self)
        self.player.stop()
        session.steps.clear()
        self._drop_step(session)
        self.engine.hangup(session.call)

    def shutdown(self) -> None:
        self.end_call("shutdown")
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)

    # -- commands from Home Assistant ------------------------------------

    def handle_command(self, command: object) -> None:
        """Run one command (main thread). Never raises."""
        if isinstance(command, str):
            command = {"command": command}
        if not isinstance(command, dict):
            _LOG.warning("Ignoring a command that is not a mapping")
            return
        name = str(command.get("command") or "").strip().lower()
        try:
            if name == "call":
                self._cmd_call(command)
            elif name in ("say", "play", "stream", "talk", "tone", "steps"):
                self._cmd_play(command)
            elif name == "menu":
                self._cmd_menu(command)
            elif name == "stop":
                self._require_active()
                self._set_steps([], False)
            elif name == "hangup":
                if self.session is None:
                    raise CommandError("there is no call to hang up")
                self.end_call("completed")
            elif name == "dtmf":
                session = self._require_active()
                digits = str(command.get("digits") or "")
                if not digits or any(d not in "0123456789*#ABCD" for d in digits.upper()):
                    raise CommandError("dtmf: digits must be made of 0-9, *, # and A-D")
                self.engine.send_dtmf(session.call, digits)  # type: ignore[union-attr]
            elif name == "status":
                _LOG.info("Status: %s", {**self.status(), "number": mask_number(self.status()["number"])})
                self._publish()
            else:
                raise CommandError(f"unknown command '{name}'")
        except CommandError as err:
            _LOG.warning("Command '%s' refused: %s", name, err)

    def _require_active(self) -> Session:
        if self.session is None or self.session.state != "active":
            raise CommandError("there is no answered call")
        return self.session

    def _set_steps(self, steps: list[Step], hangup_when_done: bool) -> None:
        session = self._require_active()
        if session.capture is not None:
            session.capture.abort(self)
        if session.menu and (session.announce_at is not None or getattr(session.step, "menu_announcement", False)):
            # Home Assistant answers a menu action: speak the menu after its answer.
            session.announce_at = None
            session.announce_after_steps = bool(steps)
        if session.hangup_at is not None:
            session.hangup_at = None
            hangup_when_done = True
        self.player.stop()
        self._drop_step(session)
        session.steps = deque(steps)
        session.hangup_when_done = hangup_when_done
        session.last_activity = self.clock()

    def _cmd_play(self, command: dict) -> None:
        self._require_active()
        steps = parse_steps(self.cfg, command)
        if not steps:
            raise CommandError("nothing to play: give say, play, stream, talk, tone or steps")
        self._set_steps(steps, bool(command.get("hangup_after", False)))

    def _cmd_menu(self, command: dict) -> None:
        """Put the current call into a menu of the menu tree (or out of it)."""
        session = self._require_active()
        target = command.get("menu")
        if target in (False, "", "off"):
            session.menu, session.menu_stack = "", []
            session.announce_at, session.announce_after_steps = None, False
            return
        if self.menu_tree is None:
            raise CommandError("no menu file is configured (option menu_file)")
        name = self.menu_tree.start if target in (None, True) else str(target)
        if name not in self.menu_tree.menus:
            raise CommandError(f"there is no menu '{name}'")
        session.menu_stack = []
        self._enter_menu(session, name)

    def _cmd_call(self, command: dict) -> None:
        target = str(command.get("target") or command.get("number") or "").strip()
        try:
            number, name = self.cfg.resolve_target(target)
        except ConfigError as err:
            self._refuse(target, "", "not_allowed", str(err))
            return
        if self.session is not None or self._pending_call:
            self._refuse(number, name, "busy", "another call is in progress")
            return
        if self.engine is None or (self.cfg.sip.register and not self.registered):
            self._refuse(number, name, "not_registered", "not registered with the PBX")
            return
        now = self.clock()
        while self._outgoing_times and now - self._outgoing_times[0] > 3600:
            self._outgoing_times.popleft()
        if len(self._outgoing_times) >= self.cfg.max_calls_per_hour:
            self._refuse(
                number, name, "rate_limited", f"more than {self.cfg.max_calls_per_hour} calls in the last hour"
            )
            return
        try:
            steps = parse_steps(self.cfg, command)
        except CommandError as err:
            self._refuse(number, name, "invalid", str(err))
            return
        if not steps:
            steps = [ToneStep("alert"), ToneStep("alert")]
        hangup_when_done = not bool(command.get("keep_open", False))
        self._pending_call = True

        def check_then_dial() -> None:
            blocked = self.ha.blocked_by(self.cfg.block_entities) if self.cfg.block_entities else None
            self.run_soon(lambda: self._dial(number, name, steps, hangup_when_done, blocked))

        self.background(check_then_dial)

    def _dial(self, number: str, name: str, steps: list[Step], hangup_when_done: bool, blocked: str | None) -> None:
        self._pending_call = False
        if blocked:
            self._refuse(number, name, "blocked", f"calls are blocked by {blocked}")
            return
        if self.session is not None:
            self._refuse(number, name, "busy", "another call is in progress")
            return
        try:
            call = self.engine.make_call(number)  # type: ignore[union-attr]
        except RuntimeError as err:
            self._refuse(number, name, "failed", str(err))
            return
        now = self.clock()
        self._outgoing_times.append(now)
        self.session = session = Session("outgoing", number, name, call, created=now)
        session.steps = deque(steps)
        session.hangup_when_done = hangup_when_done
        _LOG.info("Calling %s", session.who)
        self._call_event(session, "dialing")
        self._publish()

    # -- SIP engine callbacks ----------------------------------------------

    def on_registration(self, registered: bool, code: int, reason: str) -> None:
        if registered != self.registered or (not registered and code != self._reg_code):
            if registered:
                _LOG.info("Registered with the PBX as extension %s", self.cfg.sip.username)
            elif code == 200:
                _LOG.info("Unregistered from the PBX")
            else:
                _LOG.warning("Not registered with the PBX (%s %s)", code, reason)
        self.registered, self._reg_code = registered, code
        self._publish()

    def on_incoming(self, call: object, remote_uri: str) -> None:
        number = number_from_uri(remote_uri)
        allowed, name = self.cfg.incoming_allowed(number)
        if self.session is not None or self._pending_call:
            _LOG.info("Incoming call from %s refused: busy", name or mask_number(number) or "unknown caller")
            self.engine.hangup(call, 486)  # type: ignore[union-attr]
            return
        now = self.clock()
        self.session = session = Session("incoming", number, name, call, created=now, state="ringing")
        session.authenticated = not self.cfg.pin
        self.engine.answer(call, 180)  # type: ignore[union-attr]
        self._publish()

        def check_then_answer() -> None:
            blocked = self.ha.blocked_by(self.cfg.block_entities) if self.cfg.block_entities else None
            self.run_soon(lambda: self._answer(session, allowed, blocked))

        self.background(check_then_answer)

    def _answer(self, session: Session, allowed: bool, blocked: str | None) -> None:
        if self.session is not session:
            return  # the caller gave up meanwhile
        who = session.who or "unknown caller"
        if blocked:
            # No Home Assistant event on purpose: nothing may be triggered now.
            _LOG.info("Incoming call from %s not answered: calls are blocked by %s", who, blocked)
            session.end_reason = "blocked"
            self.engine.hangup(session.call, 480)  # type: ignore[union-attr]
            return
        if not allowed:
            _LOG.warning("Incoming call from %s refused (incoming_calls: %s)", who, self.cfg.incoming_calls)
            session.end_reason = "not_allowed"
            self.engine.hangup(session.call, 403)  # type: ignore[union-attr]
            return
        _LOG.info("Incoming call from %s", who)
        self._call_event(session, "ringing")
        self.engine.answer(session.call, 200)  # type: ignore[union-attr]

    def on_call_state(self, call: object, state: str, code: int, reason: str) -> None:
        session = self.session
        if session is None or session.call is not call:
            return
        now = self.clock()
        if state == "ringing":
            if session.direction == "outgoing" and session.state == "dialing":
                session.state = "ringing"
                self._call_event(session, "ringing")
                self._publish()
        elif state == "answered":
            session.state = "active"
            session.answered = session.last_activity = session.last_block_check = now
            if session.direction == "incoming" and not session.steps:
                if not session.authenticated:
                    self._prompt(session, self.cfg.prompts.pin, "ready")
                elif self.menu_tree is not None:
                    self._enter_menu(session, self.menu_tree.start)
                else:
                    self._prompt(session, self.cfg.prompts.menu, "ready")
            _LOG.info("Call with %s answered", session.who)
            self._call_event(session, "answered")
            self._publish()
        elif state == "ended":
            if session.capture is not None:
                session.capture.abort(self)
            self.player.stop()
            self._drop_step(session)
            self.session = None
            duration = round(now - session.answered) if session.answered else 0
            result = session.end_reason
            if not result:
                result = "remote_hangup" if session.answered else _SIP_REASONS.get(code, "failed")
            _LOG.info("Call with %s ended: %s (%d s)", session.who, result, duration)
            if not (session.direction == "incoming" and result == "blocked"):
                self._call_event(session, "ended", reason=result, duration=duration, sip_code=code)
            self._publish()

    def on_dtmf(self, call: object, digit: str) -> None:
        session = self.session
        if session is None or session.call is not call or session.state != "active":
            return
        now = self.clock()
        session.last_activity = now
        if session.capture is not None:
            session.capture.digit(self, digit, now)
            return
        if getattr(session.step, "interruptible", False):
            self.player.stop()  # the caller already knows what to press
            self._drop_step(session)
        if session.menu and session.authenticated and self.menu_tree is not None:
            self._menu_key(session, digit, now)
            return
        if digit == "#":
            if session.digits:
                self._code_entered(session)
        elif digit == "*":
            session.digits = ""
            if getattr(session.step, "stoppable", False):
                # * ends listening or talking; the call goes on with what comes next.
                _LOG.info("Call with %s: %s stopped with *", session.who, session.step.label)
                self.player.stop()
                self._drop_step(session)
        elif digit.isalnum():
            session.digits = (session.digits + digit)[-32:]
            session.last_digit = now

    # -- phone menu tree ---------------------------------------------------

    def _enter_menu(self, session: Session, name: str) -> None:
        if session.menu and session.menu != name:
            session.menu_stack.append(session.menu)
            del session.menu_stack[:-8]
        session.menu = name
        self._announce_menu(session)

    def _announce_menu(self, session: Session) -> None:
        """Speak the current menu now, instead of whatever is playing."""
        assert self.menu_tree is not None
        session.announce_at, session.announce_after_steps = None, False
        prompt = self.menu_tree.menus[session.menu].prompt
        if not prompt and not self.cfg.feedback_tones:
            return
        self.player.stop()
        self._drop_step(session)
        session.steps = deque([PromptStep(prompt, "ready", menu_announcement=True)])

    def _menu_key(self, session: Session, digit: str, now: float) -> None:
        tree = self.menu_tree
        assert tree is not None
        menu = tree.menus[session.menu]
        key = menu.keys.get(digit)
        session.digits = ""
        if key is None:
            if digit == tree.back_key:
                session.menu = session.menu_stack.pop() if session.menu_stack else tree.start
                self._announce_menu(session)
            elif digit == tree.repeat_key:
                self._announce_menu(session)
            elif digit != "#":
                self.player.stop()
                self._drop_step(session)
                session.steps = deque([PromptStep("", "error")])
                session.announce_after_steps = True
            return
        if key.menu:
            self._enter_menu(session, key.menu)
            return
        action = key.action or ("talk" if key.talk else "stream")
        _LOG.info("Menu %s, key %s: %s%s (%s)", menu.name, digit, action,
                  f" {key.talk or key.stream}" if not key.action else "", session.who)  # fmt: skip
        data = {"action": action, "menu": menu.name, "key": digit, "direction": session.direction,
                "number": session.number, "name": session.name, "call_id": session.id}  # fmt: skip
        if not key.action:
            # Something the app does itself: listen to a stream, or two-way audio.
            data["stream"] = key.talk or key.stream
            try:
                step: Step = (
                    TalkStep(self.cfg, key.talk, key.duration or None)
                    if key.talk
                    else StreamStep(self.cfg, key.stream, key.duration or None)
                )
            except CommandError as err:
                _LOG.warning("Menu %s, key %s: %s", menu.name, digit, err)
                step = PromptStep("", "error")
            self._event(EVENT_MENU, data)
            self.player.stop()
            self._drop_step(session)
            session.steps = deque([step])
            session.announce_at = None
            session.announce_after_steps = True  # speak the menu again when it ends
            return
        self._event(EVENT_MENU, data)
        self.player.stop()
        self._drop_step(session)
        session.steps.clear()
        session.announce_at, session.announce_after_steps = None, False
        if key.then == "hangup":
            session.hangup_at = now + MENU_ANNOUNCE_DELAY
        elif key.then in ("back", "main"):
            if key.then == "back" and session.menu_stack:
                session.menu = session.menu_stack.pop()
            else:
                session.menu, session.menu_stack = tree.start, []
            session.announce_at = now + MENU_ANNOUNCE_DELAY

    def _prompt(self, session: Session, file: str, tone: str) -> None:
        """Play one of the call's own prompts now, instead of whatever is playing."""
        if not file and not self.cfg.feedback_tones:
            return
        self.player.stop()
        self._drop_step(session)
        session.steps = deque([PromptStep(file, tone)])

    def _feedback(self, session: Session, tone: str) -> None:
        """Play a short tone, unless something else is playing."""
        if self.cfg.feedback_tones and session.step is None and not session.steps:
            session.steps.append(ToneStep(tone))

    def _code_entered(self, session: Session) -> None:
        code, session.digits = session.digits, ""
        if not session.authenticated:
            if hmac.compare_digest(code.encode(), self.cfg.pin.encode()):
                session.authenticated = True
                _LOG.info("Caller %s entered the PIN", session.who)
                if self.menu_tree is not None:
                    self._enter_menu(session, self.menu_tree.start)
                else:
                    self._prompt(session, self.cfg.prompts.menu, "ok")
                self._call_event(session, "authenticated")
                return
            session.pin_failures += 1
            _LOG.warning("Wrong PIN from %s (%d of %d)", session.who, session.pin_failures, MAX_PIN_FAILURES)
            if session.pin_failures >= MAX_PIN_FAILURES:
                self.end_call("pin_failed")
            else:
                self._prompt(session, self.cfg.prompts.wrong_pin, "error")
            return
        _LOG.info("Code %s from %s", code, session.who)
        self._feedback(session, "ok")
        self._event(
            EVENT_DTMF,
            {"code": code, "direction": session.direction, "number": session.number,
             "name": session.name, "call_id": session.id},
        )  # fmt: skip
