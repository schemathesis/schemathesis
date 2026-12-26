"""Per-operation identity selection for WFC documents that list several users."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from schemathesis.auths import credential_containers
from schemathesis.core.transport import AUTH_REJECTION_STATUSES

if TYPE_CHECKING:
    from schemathesis.auths import AuthContext, AuthProvider
    from schemathesis.core.spec import SchemaMetadata
    from schemathesis.generation.case import Case


def _is_accepted(status_code: int) -> bool:
    """Whether the response proves the request got past authorization; only a served response does.

    A rejected payload or a missing resource is decided before the role check and must not decide the assignment.
    """
    return 200 <= status_code < 400


ANONYMOUS = "<anonymous>"


class _AnonymousAuthProvider:
    """Send no credentials. Returning `None` leaves the request untouched."""

    def get(self, case: Case, context: AuthContext) -> Any:
        return None

    def set(self, case: Case, data: Any, context: AuthContext) -> None:  # pragma: no cover
        pass


class EscalatingAuthProvider:
    """Try each identity in document order, moving on from the ones an operation refuses until one is accepted."""

    __slots__ = (
        "providers",
        "names",
        "_assigned",
        "_decided_labels",
        "_accounts_proven",
        "_refused_early",
        "_credential_checking_labels",
        "_lock",
        "peers",
        "_pinned",
        "_probed",
    )

    def __init__(
        self,
        providers: list[AuthProvider],
        names: list[str],
        *,
        peers: tuple[str, ...] = (),
        pinned: str | None = None,
    ) -> None:
        # Some stacks refuse a bad `Authorization` header and serve the request without it. Anonymous goes second,
        # so credentials that never work cost one request to find out.
        self.providers = [providers[0], _AnonymousAuthProvider(), *providers[1:]]
        self.names = [names[0], ANONYMOUS, *names[1:]]
        self._assigned: dict[str, int] = {}
        # Operations that have accepted an identity keep their identity for the rest of the run.
        self._decided_labels: set[str] = set()
        # An API may create its accounts mid-run, so a 401 before any credentials are known to work is not final.
        self._accounts_proven = False
        # Earliest identity each operation refused with a 401 before then.
        self._refused_early: dict[str, int] = {}
        # Operations that responded with a 401, so a success on them means the credentials were checked.
        self._credential_checking_labels: set[str] = set()
        self._lock = threading.Lock()
        # Identities that must not see each other's objects.
        self.peers = peers
        # A pinned identity keeps every operation; the others stay loaded only for peer probes.
        self._pinned = self.names.index(pinned) if pinned is not None else None
        self._probed: set[tuple[str, ...]] = set()

    def index_for(self, label: str) -> int:
        if self._pinned is not None:
            return self._pinned
        return self._assigned.get(label, 0)

    def is_assigned(self, label: str, identity: str | None) -> bool:
        """Whether requests to `label` currently go out as `identity`."""
        return self.names[self.index_for(label)] == (identity if identity is not None else ANONYMOUS)

    def provider_for(self, name: str) -> AuthProvider:
        return self.providers[self.names.index(name)]

    def mark_probed(self, key: tuple[str, ...]) -> bool:
        """Whether `key` is probed for the first time in this run."""
        with self._lock:
            if key in self._probed:
                return False
            self._probed.add(key)
            return True

    def get(self, case: Case, context: AuthContext) -> Any:
        # The operation may move to another identity before `set`, so the credentials keep the one they belong to.
        # A case that already has credentials keeps its identity, or they would mix with those of another one.
        identity = case.auth_identity
        index = self.index_for(context.operation.label) if identity is None else self.names.index(identity)
        data = self.providers[index].get(case, context)
        return (index, data) if data is not None else None

    def set(self, case: Case, data: Any, context: AuthContext) -> None:
        index, credentials = data
        case._auth_identity = self.names[index]
        before = credential_containers(case)
        self.providers[index].set(case, credentials, context)
        # A repeated login may put the same values again.
        known = {(location, name) for location, name, _ in case._replaceable_credentials}
        case._replaceable_credentials = [
            (location, name, value)
            for location, values in credential_containers(case).items()
            for name, value in values.items()
            if before[location].get(name) != value or (location, name) in known
        ]

    def record(self, label: str, identity: str | None, status_code: int) -> None:
        """Update the assignment for `label` with one response, sent as `identity`."""
        if self._pinned is not None:
            return
        # Anonymous cases and cases with credentials left out on purpose are untagged; both went without credentials.
        sent = self.names.index(identity if identity is not None else ANONYMOUS)
        with self._lock:
            if status_code == 401:
                self._credential_checking_labels.add(label)
            # A 403 accepted the credentials and refused only the role. A success proves nothing on an
            # operation that may never look at credentials.
            if (
                not self._accounts_proven
                and self.names[sent] != ANONYMOUS
                and (status_code == 403 or (_is_accepted(status_code) and label in self._credential_checking_labels))
            ):
                self._accounts_proven = True
                self._retry_refused_early()
            if label in self._decided_labels:
                return
            current = self._assigned.get(label, 0)
            if _is_accepted(status_code):
                # A case may leave its credentials out on purpose, so its success does not make the operation anonymous.
                if identity is not None or sent == current:
                    self._assigned[label] = sent
                    self._decided_labels.add(label)
                return
            # Both say the identity cannot do this operation; a 401 here already survived a token refresh and replay.
            if status_code not in AUTH_REJECTION_STATUSES:
                return
            # Cases may have an identity picked before earlier responses moved the assignment on.
            if sent != current:
                return
            if status_code == 401 and not self._accounts_proven and self.names[sent] != ANONYMOUS:
                self._refused_early.setdefault(label, sent)
            # One denial is enough: an operation may get only a couple of requests, below any higher threshold.
            # A server may also deny a request for its data, so after the last identity the walk starts over.
            self._assigned[label] = (current + 1) % len(self.providers)

    def _retry_refused_early(self) -> None:
        for label, index in self._refused_early.items():
            self._assigned[label] = index
            self._decided_labels.discard(label)
        self._refused_early.clear()

    def snapshot(self) -> dict[str, str]:
        """Identity per operation, including the ones that never had to escalate."""
        with self._lock:
            labels = set(self._assigned) | self._decided_labels
            return {label: self.names[self._assigned.get(label, 0)] for label in labels}

    def restore(self, assignments: dict[str, str]) -> None:
        """Start from what a previous run decided; escalation still corrects it if the API changed."""
        if self._pinned is not None:
            return
        index_by_name = {name: index for index, name in enumerate(self.names)}
        with self._lock:
            for label, name in assignments.items():
                index = index_by_name.get(name)
                if index is not None:
                    self._assigned[label] = index


def escalating_provider(schema: SchemaMetadata) -> EscalatingAuthProvider | None:
    """`[auth.wfc]` registers at most one, so there is nothing to merge across providers."""
    return next((p for p in schema.auth.providers if isinstance(p, EscalatingAuthProvider)), None)


def identity_assignments(schema: SchemaMetadata) -> dict[str, str]:
    """Per-operation identities decided so far, for persistence."""
    provider = escalating_provider(schema)
    return provider.snapshot() if provider is not None else {}


def restore_identity_assignments(schema: SchemaMetadata, assignments: dict[str, str]) -> None:
    provider = escalating_provider(schema)
    if provider is not None:
        provider.restore(assignments)


def record_auth_outcome(case: Case, status_code: int) -> None:
    """Let an escalating provider learn from this response."""
    provider = escalating_provider(case.operation.schema)
    if provider is not None:
        provider.record(case.operation.label, case.auth_identity, status_code)
