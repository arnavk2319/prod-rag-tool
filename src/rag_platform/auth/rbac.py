"""Roles, the role-to-label mapping and the route x role matrix (single source of truth)."""

from typing import Final

VIEWER: Final = "viewer"
ANALYST: Final = "analyst"
ADMIN: Final = "admin"
AUDITOR: Final = "auditor"
ROLES: Final = (VIEWER, ANALYST, ADMIN, AUDITOR)

# A role also grants the roles it contains (analyst can do what viewer can; admin both).
# auditor stands alone: it reads audit and versions and cannot chat or upload.
_GRANTS: Final[dict[str, frozenset[str]]] = {
    VIEWER: frozenset({VIEWER}),
    ANALYST: frozenset({VIEWER, ANALYST}),
    ADMIN: frozenset({VIEWER, ANALYST, ADMIN}),
    AUDITOR: frozenset({AUDITOR}),
}

# role -> labels, written to role_labels by the seed. Labels are the only ACL input.
ROLE_LABELS: Final[dict[str, tuple[str, ...]]] = {
    VIEWER: ("public",),
    ANALYST: ("public", "internal"),
    ADMIN: ("public", "internal", "restricted-credit"),
    AUDITOR: ("public", "internal"),
}


def effective_roles(roles: frozenset[str] | set[str] | list[str]) -> frozenset[str]:
    out: set[str] = set()
    for r in roles:
        out |= _GRANTS.get(r, frozenset())
    return frozenset(out)


def allows(roles: frozenset[str] | set[str] | list[str], allowed: tuple[str, ...]) -> bool:
    return bool(effective_roles(roles) & set(allowed))


_ANY_CHAT_USER = (VIEWER,)
_ADMIN = (ADMIN,)
_ANALYST = (ANALYST,)
_AUDIT_READ = (AUDITOR, ADMIN)
# Traces: a chat user sees their own; the route widens to the tenant for admin and auditor.
_TRACE_READ = (VIEWER, AUDITOR)

# operation_id -> roles allowed (any one suffices, after expansion). None = any signed-in user.
# Public operations (get_config, login, healthz, readyz, metrics) are not listed.
ROUTE_ROLES: Final[dict[str, tuple[str, ...] | None]] = {
    "get_me": None,
    "list_documents": _ANY_CHAT_USER,
    "get_document": _ANY_CHAT_USER,
    "get_chunk": _ANY_CHAT_USER,
    "create_document": _ANALYST,
    "get_job": _ANALYST,
    "delete_document": _ADMIN,
    "create_chat": _ANY_CHAT_USER,
    "list_chats": _ANY_CHAT_USER,
    "get_chat": _ANY_CHAT_USER,
    "update_chat": _ANY_CHAT_USER,
    "delete_chat": _ANY_CHAT_USER,
    "create_message": _ANY_CHAT_USER,
    "get_message_trace": _ANY_CHAT_USER,
    "list_traces": _TRACE_READ,
    "get_trace": _TRACE_READ,
    "list_index_versions": _AUDIT_READ,
    "stage_index_version": _ADMIN,
    "commit_index_version": _ADMIN,
    "rollback_index_version": _ADMIN,
    "list_quarantine": _ADMIN,
    "release_quarantine": _ADMIN,
    "delete_quarantine": _ADMIN,
    "get_registry_pointers": _ADMIN,
    "put_registry_pointers": _ADMIN,
    "get_flag": _ADMIN,
    "put_flag": _ADMIN,
    "list_audit": _AUDIT_READ,
    "verify_audit": _AUDIT_READ,
    "get_system_health": _ADMIN,
}
