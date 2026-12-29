"""
Fields a signed-in user may not change on their own account.

Shared by PUT /users/profile and the self path of PUT /admin/users/{id}: the
admin route used to check the status permission only when the target was
someone else, so any user could set their own status through it, and both
routes let a user change their e-mail with no password and no verification
(stolen token -> new e-mail -> password reset -> account taken over).
"""
from typing import Any, Dict, Optional

from app.core.errors import ErrorCode, TranslatedException

# Never writable on one's own account, whatever the route.
SELF_FORBIDDEN_FIELDS = frozenset({"status"})


def strip_self_protected_fields(update: Dict[str, Any], current_email: Optional[str]) -> Dict[str, Any]:
    """Return the update a user may apply to their own account.

    None values are dropped, ``status`` is dropped, and an e-mail different
    from the current one is refused (403 ERR_SELF_EMAIL_CHANGE): support
    changes it after checking the person's identity.
    """
    data = {k: v for k, v in update.items() if v is not None and k not in SELF_FORBIDDEN_FIELDS}
    new_email = data.pop("email", None)
    if new_email is not None and str(new_email).strip().lower() != (current_email or "").strip().lower():
        raise TranslatedException(ErrorCode.SELF_EMAIL_CHANGE_FORBIDDEN)
    return data
