"""Logging setup shared by the supervisor process and the SIP worker."""

from __future__ import annotations

import logging
import os
import sys

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


_STREAM = None


def _own_stdout():
    """A private copy of stdout for our log lines.

    While PJSIP starts, file descriptors 1 and 2 are pointed at /dev/null for a
    moment to hide the noise of native libraries (see sip._quiet). Lines logged
    by other threads in that moment must not be lost with it, so the log
    handler writes to its own duplicate of the original stdout.
    """
    global _STREAM
    if _STREAM is None:
        try:
            _STREAM = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1, encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):  # stdout is not a real file (tests)
            _STREAM = sys.stdout
    return _STREAM


def setup(level: str = "info", tag: str = "") -> logging.Logger:
    """Log to stdout in the style of the Home Assistant app log."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(_own_stdout())
    prefix = f"{tag} " if tag else ""
    handler.setFormatter(logging.Formatter(f"[%(asctime)s] %(levelname)s: {prefix}%(message)s", datefmt="%H:%M:%S"))
    root.addHandler(handler)
    root.setLevel(_LEVELS.get(level, logging.INFO))
    return logging.getLogger("phone_bridge")


def mask_number(number: str) -> str:
    """Hide most of a phone number in logs (keeps the last 3 digits)."""
    if len(number) <= 4:
        return number
    return "*" * (len(number) - 3) + number[-3:]
