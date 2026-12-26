from __future__ import annotations

from schemathesis.specs.openapi.stateful.dependencies.naming import normalize_for_matching

_SECRET = frozenset({"password", "passwd", "pwd", "pass", "secret", "passphrase", "passcode"})
_IDENTIFIER = frozenset(
    {
        "username",
        "user",
        "login",
        "account",
        "accountname",
        "phone",
        "phonenumber",
    }
)
_EMAIL = frozenset({"email", "mail", "emailaddress"})
_PRIVILEGED_ROLES = frozenset({"admin", "administrator", "superadmin", "superuser", "root", "owner"})


def is_secret(name: str) -> bool:
    return normalize_for_matching(name) in _SECRET


def is_email(name: str) -> bool:
    return normalize_for_matching(name) in _EMAIL


def is_credential(name: str) -> bool:
    normalized = normalize_for_matching(name)
    return normalized in _SECRET or normalized in _IDENTIFIER or normalized in _EMAIL


def privileged_value(values: list[object]) -> object | None:
    """The value granting the most access, such as `ADMIN` among the roles a sign-up offers."""
    return next(
        (value for value in values if isinstance(value, str) and normalize_for_matching(value) in _PRIVILEGED_ROLES),
        None,
    )
