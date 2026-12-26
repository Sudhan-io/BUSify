import hashlib
import hmac
from backend.app.config import settings


def hash_student_id(
    student_id: str,
    salt: str | None = None,
    scope: str | None = None,
) -> str:
    """
    Computes a deterministic HMAC-SHA256 digest of a student ID to protect
    student privacy and prevent cross-institution correlation.
    """
    if not isinstance(student_id, str) or not student_id.strip():
        raise ValueError("student_id must be a non-empty string.")
    used_salt = salt if salt is not None else settings.STUDENT_HASH_SALT
    if not isinstance(used_salt, str) or not used_salt.strip():
        raise ValueError("HMAC salt must be a non-empty string.")

    normalized_id = student_id.strip().upper()
    if scope is not None and scope.strip():
        message = f"{scope.strip().upper()}:{normalized_id}"
    else:
        message = normalized_id

    return hmac.new(
        used_salt.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
