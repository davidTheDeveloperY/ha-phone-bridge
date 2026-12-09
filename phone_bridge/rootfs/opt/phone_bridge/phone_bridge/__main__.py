"""Supervisor process: owns the VPN, runs the SIP worker and restarts it.

Kept free of native libraries on purpose, so it survives anything that happens
inside the SIP worker. It forwards commands from the container's stdin (the
`hassio.app_stdin` action) to the worker.
"""

from __future__ import annotations

import logging
import signal
import subprocess
import sys
import threading
import time

from . import EXIT_RESTART, __version__
from .config import ConfigError, load
from .ha import HomeAssistant
from .log import setup
from .vpn import VpnManager, environment_ok

_LOG = logging.getLogger("phone_bridge")


class Supervisor:
    def __init__(self) -> None:
        self.stopping = threading.Event()
        self.worker: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def forward_stdin(self) -> None:
        for line in sys.stdin.buffer:
            if not line.strip():
                continue
            with self._lock:
                worker = self.worker
                if worker is None or worker.poll() is not None or worker.stdin is None:
                    _LOG.warning("Command dropped: the SIP worker is not running")
                    continue
                try:
                    worker.stdin.write(line if line.endswith(b"\n") else line + b"\n")
                    worker.stdin.flush()
                except OSError:
                    _LOG.warning("Command dropped: the SIP worker is not reading")
        _LOG.debug("The container's stdin was closed; no more commands can arrive")

    def stop(self, *_args) -> None:
        self.stopping.set()
        worker = self.worker
        if worker and worker.poll() is None:
            worker.terminate()

    def run_worker(self) -> None:
        delay = 2
        while not self.stopping.is_set():
            started = time.monotonic()
            with self._lock:
                self.worker = subprocess.Popen(  # noqa: S603
                    [sys.executable, "-u", "-m", "phone_bridge.worker"], stdin=subprocess.PIPE
                )
            code = self.worker.wait()
            if self.stopping.is_set():
                break
            if code == EXIT_RESTART:
                delay = 2
            elif time.monotonic() - started > 120:
                delay = 2
                _LOG.warning("SIP worker stopped (code %s); restarting", code)
            else:
                delay = min(delay * 2, 60)
                _LOG.warning("SIP worker stopped (code %s); restarting in %d s", code, delay)
            self.stopping.wait(delay)


def main() -> int:
    try:
        cfg = load()
    except ConfigError as err:
        setup("info")
        _LOG.error("Configuration problem: %s", err)
        _LOG.error("The app stops here. Fix the option above and start the app again.")
        return 1
    setup(cfg.log_level)
    _LOG.info("Phone Bridge %s starting", __version__)
    _LOG.info(
        "Extension %s at %s; outgoing calls: %s; incoming calls: %s; %d contact(s), %d stream(s)",
        cfg.sip.username, cfg.sip.server, cfg.outgoing_calls, cfg.incoming_calls,
        len(cfg.contacts), len(cfg.streams),
    )  # fmt: skip
    ha = HomeAssistant()
    if ha.standalone:
        _LOG.info("Standalone mode: Home Assistant at %s (HA_URL), no Supervisor", ha.base_url)
        if not ha.base_url.startswith(("http://", "https://")):
            _LOG.error("HA_URL must start with http:// or https://")
            return 1
        if not ha.token:
            _LOG.error("HA_TOKEN is empty: create a long-lived access token in Home Assistant and pass it in")
            return 1
        problem = ha.check()
        if problem:
            _LOG.warning("Home Assistant is not reachable yet: %s (the app keeps trying when it needs it)", problem)
    if cfg.block_entities:
        _LOG.info("Calls are blocked while any of these is not 'off': %s", ", ".join(cfg.block_entities))
    if cfg.incoming_calls == "any" and not cfg.pin:
        _LOG.warning("incoming_calls is 'any' and no PIN is set: every caller can send codes")

    vpn = None
    if cfg.vpn.enabled:
        if not environment_ok():
            _LOG.error("/dev/net/tun is missing; the VPN cannot start")
            return 1
        vpn = VpnManager(cfg.vpn, verbose=cfg.log_level == "debug")
        vpn.start()

    supervisor = Supervisor()
    signal.signal(signal.SIGTERM, supervisor.stop)
    signal.signal(signal.SIGINT, supervisor.stop)
    threading.Thread(target=supervisor.forward_stdin, name="stdin", daemon=True).start()
    try:
        supervisor.run_worker()
    finally:
        worker = supervisor.worker
        if worker and worker.poll() is None:
            try:
                worker.wait(timeout=8)
            except subprocess.TimeoutExpired:
                worker.kill()
        if vpn:
            vpn.stop()
    _LOG.info("Phone Bridge stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
