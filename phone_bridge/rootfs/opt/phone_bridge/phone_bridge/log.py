"""Logging setup shared by the supervisor process and the SIP worker."""

from __future__ import annotations

import logging
import sys

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


def setup(level: str = "info", tag: str = "") -> logging.Logger:
    """Log to stdout in the style of the Home Assistant app log."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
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
