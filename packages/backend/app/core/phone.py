"""
Equatorial Guinea phone numbers — one normalisation for the whole backend.

National format: 9 digits starting with an operator prefix already used by
the auth and agent models (222, 333, 551, 555). Accepted inputs: the bare
national number, or with the +240 / 00240 / 240 country code, with spaces,
dots or dashes. Output: E.164 "+240XXXXXXXXX".

Phone numbers are personal data: `mask_gq_phone` is what goes to logs.
"""

from __future__ import annotations

import re
from typing import Optional

GQ_COUNTRY_CODE = "240"
GQ_NATIONAL_RE = re.compile(r"^(222|333|551|555)\d{6}$")
_SEPARATORS = re.compile(r"[\s.\-()]")


def normalize_gq_phone(raw: Optional[str]) -> Optional[str]:
    """E.164 '+240XXXXXXXXX', or None when the input is not a GQ number."""
    if raw is None:
        return None
    digits = _SEPARATORS.sub("", str(raw).strip())
    if digits.startswith("+"):
        digits = digits[1:]
    elif digits.startswith("00"):
        digits = digits[2:]
    if not digits.isdigit():
        return None
    if len(digits) == 12 and digits.startswith(GQ_COUNTRY_CODE):
        digits = digits[3:]
    if not GQ_NATIONAL_RE.match(digits):
        return None
    return f"+{GQ_COUNTRY_CODE}{digits}"


def mask_gq_phone(raw: Optional[str]) -> str:
    """'+240*****3456' — safe for logs. Never raises."""
    if not raw:
        return "-"
    digits = re.sub(r"\D", "", str(raw))
    return f"+{GQ_COUNTRY_CODE}*****{digits[-4:]}" if len(digits) >= 4 else "***"
