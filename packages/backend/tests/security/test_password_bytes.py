"""bcrypt reads 72 BYTES, not characters (bcrypt>=5 raises beyond that).

Regression: the service compared len(str) to 72. A 40-character password with
accents/emoji is > 72 bytes: sign-up crashed in bcrypt and existing users whose
hash was made by bcrypt<5 (silent 72-byte truncation) could no longer log in.
"""
import asyncio

import bcrypt
import pytest

from app.modules.auth.services.password_service import BCRYPT_MAX_BYTES, PasswordService

SVC = PasswordService(rounds=4)  # fast rounds: behaviour, not cost, is under test
LONG_UNICODE = "Ñandú-😀" * 7  # 49 characters, 84 UTF-8 bytes


def run(coro):
    return asyncio.run(coro)


def test_fixture_is_short_in_chars_but_long_in_bytes():
    assert len(LONG_UNICODE) < 72 < len(LONG_UNICODE.encode("utf-8"))


def test_hash_rejects_more_than_72_bytes_with_a_clear_error():
    with pytest.raises(ValueError, match="bytes"):
        run(SVC.hash_password(LONG_UNICODE))


def test_hash_accepts_exactly_72_ascii_bytes():
    pw = "Aa1!" + "x" * (BCRYPT_MAX_BYTES - 4)
    h = run(SVC.hash_password(pw))
    assert run(SVC.verify_password(pw, h))


def test_legacy_hash_of_long_unicode_password_still_verifies():
    # bcrypt<5 silently hashed the first 72 bytes: reproduce such a stored hash.
    legacy = bcrypt.hashpw(LONG_UNICODE.encode("utf-8")[:72], bcrypt.gensalt(rounds=4)).decode()
    assert run(SVC.verify_password(LONG_UNICODE, legacy)) is True
    assert run(SVC.verify_password(LONG_UNICODE + "x", legacy)) is True   # same first 72 bytes
    assert run(SVC.verify_password("Wrong-Password-1!", legacy)) is False


def test_strength_check_reports_the_byte_limit():
    issues = SVC.check_password_strength(LONG_UNICODE)["issues"]
    assert any("bytes" in i for i in issues)
    assert SVC.check_password_strength(LONG_UNICODE)["valid"] is False


@pytest.mark.parametrize("pw", ["Taxasge#Strong2099", "xX-FACIL-2099!q", "MyFacil#2026x"])
def test_platform_name_passwords_are_rejected(pw):
    # Default passwords once committed to this public repository were built on the platform name
    # (values here are fictitious).
    assert SVC.check_password_strength(pw)["valid"] is False
