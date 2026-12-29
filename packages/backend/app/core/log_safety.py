"""
Process-wide loguru configuration: no variable values, no personal data.

Until now nothing configured loguru, so its default handler ran with
``diagnose=True``: every logged exception (e.g. the global handler in
main.py, ``logger.exception``) printed the value of each local variable of
each frame - a password, reset token or verification code in a login frame
included - into Cloud Logging. About a hundred log lines also wrote e-mail
addresses and phone numbers in clear.

``configure_logging`` replaces the default handler with one that:
- never renders variable values (``diagnose=False``);
- masks e-mail addresses and phone numbers in the whole formatted record,
  traceback and exception messages included (e.g. asyncpg's
  "Key (email)=(...) already exists").

The masking is a safety net; call sites should still log identifiers (user
id, request id) rather than personal data.
"""

from __future__ import annotations

import os
import re
import sys
from typing import TextIO

from loguru import logger

_EMAIL = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9-])[A-Za-z0-9.-]*\.([A-Za-z]{2,})\b")
# International numbers (+ and 8-15 digits, optional spaces) and Equatorial
# Guinea numbers written with the country code but without "+".
_PHONE_INTL = re.compile(r"\+\d(?:[ ]?\d){7,14}\b")
_PHONE_GQ = re.compile(r"\b240\d{9}\b")

_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | "
    "{name}:{function}:{line} | {message}\n{exception}"
)


def _mask_phone(match: "re.Match[str]") -> str:
    digits = re.sub(r"\D", "", match.group(0))
    prefix = "+" if match.group(0).startswith("+") else ""
    return f"{prefix}{digits[:3]}{'*' * max(len(digits) - 5, 3)}{digits[-2:]}"


def mask_personal_data(text: str) -> str:
    """Mask e-mail addresses and phone numbers in ``text``."""
    text = _EMAIL.sub(r"\1***@\2***.\3", text)
    text = _PHONE_INTL.sub(_mask_phone, text)
    return _PHONE_GQ.sub(_mask_phone, text)


class _MaskingSink:
    def __init__(self, stream: TextIO):
        self._stream = stream

    def write(self, message: str) -> None:
        self._stream.write(mask_personal_data(str(message)))
        self._stream.flush()


def configure_logging(level: str | None = None, stream: TextIO | None = None) -> int:
    """Install the single masked handler. Returns the loguru handler id."""
    logger.remove()
    return logger.add(
        _MaskingSink(stream or sys.stderr),
        level=level or os.getenv("LOG_LEVEL", "INFO"),
        format=_FORMAT,
        colorize=False,
        backtrace=False,
        diagnose=False,
        enqueue=False,
    )
