"""The SIP worker process: one extension, one call at a time.

Started (and restarted after a crash) by the supervisor process in
__main__.py, which also owns the VPN. Commands arrive on stdin, one JSON value
per line.
"""

from __future__ import annotations

import json
import logging
import signal
import sys
import threading

from . import EXIT_RESTART, VPN_DEV, __version__
from .audio import Player
from .bridge import Bridge
from .config import CONFIG_DIR, ConfigError, load
from .ha import HomeAssistant
from .log import setup
from .menu import check_streams, load_menu
from .mqtt import MqttStatus
from .net import resolve, route_device, source_address

_LOG = logging.getLogger("phone_bridge")
_NETWORK_CHECK_SECONDS = 10


def local_address(cfg, server_ip: str) -> str | None:
    """Local address used to reach the PBX, or None when it is not reachable.

    With a VPN configured the PBX must be reached through the tunnel; any other
    route counts as "not reachable", so SIP credentials never leave the tunnel.
    """
    device = route_device(server_ip)
    if device is None or (cfg.vpn.enabled and device != VPN_DEV):
        return None
    return source_address(server_ip, cfg.sip.port)


def network_path(cfg) -> tuple[str, str] | None:
    """(server ip, local ip) for the PBX, or None if it is not reachable yet."""
    server_ip = resolve(cfg.sip.host)
    if not server_ip:
        return None
    local_ip = local_address(cfg, server_ip)
    return (server_ip, local_ip) if local_ip else None


def main() -> int:
    try:
        cfg = load()
    except ConfigError as err:
        setup("info")
        _LOG.error("Configuration problem: %s", err)
        return 1
    setup(cfg.log_level)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    ha = HomeAssistant()
    player = Player()
    bridge = Bridge(cfg, ha, player)
    if cfg.menu_file:
        try:
            tree = load_menu(CONFIG_DIR / cfg.menu_file)
            check_streams(tree, {stream.name: bool(stream.talk_url) for stream in cfg.streams})
            bridge.menu_tree = tree
            _LOG.info(
                "Phone menu loaded from %s: %d menu(s), starts at '%s'",
                cfg.menu_file, len(bridge.menu_tree.menus), bridge.menu_tree.start,
            )  # fmt: skip
        except ConfigError as err:
            _LOG.error("Phone menu not used: %s", err)
    mqtt = MqttStatus(
        ha,
        cfg.vpn.enabled,
        cfg.mqtt,
        on_command=lambda command: bridge.run_soon(lambda: bridge.handle_command(command)),
    )
    vpn_up = False
    bridge.on_status = lambda status: mqtt.publish({**status, "vpn": vpn_up})
    mqtt.start()

    def read_commands() -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                _LOG.warning("Ignoring a command that is not valid JSON")
                continue
            bridge.run_soon(lambda command=command: bridge.handle_command(command))
        stop.set()  # the supervisor process is gone

    threading.Thread(target=read_commands, name="commands", daemon=True).start()

    # Wait until the PBX is reachable (through the VPN, when one is configured).
    path = None
    waited = 0.0
    while not stop.is_set():
        path = network_path(cfg)
        if path:
            break
        if waited % 60 == 0:
            _LOG.info(
                "Waiting for %s",
                "the VPN tunnel to the PBX" if cfg.vpn.enabled else f"a route to {cfg.sip.host}",
            )
            if cfg.vpn.enabled and waited >= 60:
                _LOG.info(
                    "Hint: the PBX address must be inside a network routed through the VPN "
                    "(vpn.routes, or the routes in the VPN file)"
                )
        bridge.tick()
        bridge.on_status(bridge.status())
        stop.wait(2)
        waited += 2
    if stop.is_set() or path is None:
        mqtt.stop()
        return 0

    server_ip, local_ip = path
    vpn_up = cfg.vpn.enabled
    _LOG.info("PBX %s reachable from %s%s", server_ip, local_ip, " through the VPN" if cfg.vpn.enabled else "")

    # Watch the path to the PBX from a thread of its own, so a slow check can
    # never stall a call. Two misses in a row count as a change.
    path_changed = threading.Event()

    def watch_network() -> None:
        misses = 0
        while not stop.wait(_NETWORK_CHECK_SECONDS):
            misses = 0 if local_address(cfg, server_ip) == local_ip else misses + 1
            if misses >= 2:
                path_changed.set()
                return

    threading.Thread(target=watch_network, name="network", daemon=True).start()

    # Imported late: loading PJSIP is slow and not needed while waiting.
    from .sip import SipEngine

    engine = SipEngine(cfg, player, bridge)
    exit_code = 0
    try:
        engine.start(local_ip)
        bridge.engine = engine
        bridge.on_status(bridge.status())
        while not stop.is_set():
            engine.poll(20)
            bridge.tick()
            if path_changed.is_set():
                _LOG.warning("The network path to the PBX changed; restarting SIP")
                vpn_up = False
                exit_code = EXIT_RESTART
                break
    except Exception:  # noqa: BLE001
        _LOG.exception("SIP worker failed")
        exit_code = 1
    finally:
        bridge.on_status({**bridge.status(), "registered": False, "call_state": "idle"})
        bridge.shutdown()
        engine.stop()
        mqtt.stop()
    _LOG.debug("Worker %s exiting with code %s", __version__, exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
