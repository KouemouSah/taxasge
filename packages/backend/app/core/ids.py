"""
Identifier comparison helpers.

asyncpg returns ``uuid`` columns as ``uuid.UUID`` while ``UserResponse.id``,
JWT ``sub`` claims and path parameters are ``str``. A bare ``row["user_id"] !=
user_id`` is therefore always True and silently denies every owner (or, the
day someone "fixes" it with a cast in the wrong place, allows everybody).
Every ownership check compares through :func:`same_id`.
"""

from typing import Any


def same_id(a: Any, b: Any) -> bool:
    """True when ``a`` and ``b`` denote the same identifier.

    Accepts ``uuid.UUID`` or ``str`` on either side; comparison is
    case-insensitive (UUID text form). ``None`` or empty values never match,
    so a missing owner can never be mistaken for the caller.
    """
    if a is None or b is None:
        return False
    left = str(a).strip().lower()
    right = str(b).strip().lower()
    return bool(left) and left == right
