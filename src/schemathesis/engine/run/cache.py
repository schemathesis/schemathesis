"""Replay cached requests during probing and restore runtime stores; advisory (any failure no-ops)."""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import TYPE_CHECKING, cast

import requests

from schemathesis.auths import apply_configured_auth
from schemathesis.core import NOT_SET
from schemathesis.core.cache import (
    FORMAT_VERSION,
    MANIFEST_FILENAME,
    CacheWriter,
    Entry,
    Kind,
    Manifest,
    Request,
    effective_directory,
    load,
    sanitize_request,
    write,
)
from schemathesis.core.error_feedback import ObservationKind
from schemathesis.core.error_feedback.collector import parse_observations
from schemathesis.core.errors import AuthenticationError, IncorrectUsage, InvalidSchema, RefResolutionError
from schemathesis.core.parameters import ParameterLocation
from schemathesis.core.time_budget import BudgetExpired
from schemathesis.core.timing import format_timestamp
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine.recorder import ScenarioRecorder
from schemathesis.wfc.escalation import identity_assignments, restore_identity_assignments

if TYPE_CHECKING:
    from schemathesis.core.transport import HttpMethod, Response
    from schemathesis.engine.context import EngineContext
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation

_MAX_REPLAYED_ENTRIES = 100
_MAX_ENTRIES_PER_OPERATION = 100


@dataclass(slots=True)
class CacheReport:
    """One cache replay pass result; `available=False` means corrupt-but-present file."""

    replayed: int = 0
    dropped: int = 0
    skipped: int = 0
    available: bool = True


class _Outcome(Enum):
    CONFIRMED = auto()
    CONTRADICTED = auto()
    SKIPPED = auto()


class Cache:
    """Engine-scoped cache state: discovery buffer + replay/persistence bound to one run."""

    __slots__ = ("_ctx", "writer")

    def __init__(self, ctx: EngineContext) -> None:
        self._ctx = ctx
        self.writer = CacheWriter()

    def record(
        self,
        kind: Kind,
        operation: str,
        request: Request,
        observation_keys: Iterable[str] = (),
    ) -> None:
        """Capture a live discovery for end-of-run persistence."""
        self.writer.record(kind, operation, request, observation_keys=observation_keys)

    def run(self) -> CacheReport | None:
        """Replay cached entries during probing and restore runtime stores."""
        return _run(self._ctx)

    def flush(self) -> None:
        """Persist newly discovered entries from this run to disk."""
        _flush(self._ctx, self.writer)


def _run(ctx: EngineContext) -> CacheReport | None:
    """Replay cached requests, restore runtime stores; `None` if disabled or no cache file."""
    cache_config = ctx.config.cache
    if not cache_config.enabled:
        return None

    directory = effective_directory(cache_config.directory, ctx.config.named_project_title(ctx.schema.title))
    try:
        # `Path.is_file()` hides permission errors on Python 3.14+.
        (directory / MANIFEST_FILENAME).stat()
    except FileNotFoundError:
        return None
    except OSError:
        return CacheReport(available=False)
    loaded = load(directory)
    if loaded is None:
        # Present but unreadable; report it so the user notices.
        return CacheReport(available=False)
    manifest, entries = loaded
    restore_identity_assignments(ctx.schema, manifest.auth_identities)

    # Least recently replayed first, so new entries (`last_replayed_run == 0`) go before validated ones; ids break ties.
    entries.sort(key=lambda entry: (entry.last_replayed_run, entry.id))
    current_run_id = manifest.next_run_id
    manifest.next_run_id += 1

    report = CacheReport()
    survivors: list[Entry] = []
    processed = 0
    for entry in entries[:_MAX_REPLAYED_ENTRIES]:
        try:
            outcome = _verify(ctx, entry)
        except BudgetExpired:
            break
        processed += 1
        if outcome is _Outcome.CONFIRMED:
            entry.last_replayed_run = current_run_id
            survivors.append(entry)
            report.replayed += 1
        elif outcome is _Outcome.SKIPPED:
            entry.last_replayed_run = current_run_id
            survivors.append(entry)
            report.skipped += 1
        else:
            report.dropped += 1
    # Entries that were not replayed keep their `last_replayed_run`, so the next run replays them first.
    survivors.extend(entries[processed:])

    if ctx.error_feedback is not None and report.replayed:
        ctx.error_feedback.checkpoint()

    try:
        write(directory, manifest, _sanitize_entries(survivors, ctx))
    except OSError:
        # Advisory cache -- disk errors must not fail the run.
        pass

    return report


def _flush(ctx: EngineContext, writer: CacheWriter) -> None:
    """Merge newly discovered entries into the on-disk cache; errors swallowed (advisory)."""
    if not ctx.config.cache.enabled:
        return
    identities = identity_assignments(ctx.schema)
    if not writer.has_pending and not identities:
        return

    directory = effective_directory(ctx.config.cache.directory, ctx.config.named_project_title(ctx.schema.title))

    loaded = load(directory)
    if loaded is None:
        manifest = Manifest(
            format_version=FORMAT_VERSION,
            schemathesis_version=SCHEMATHESIS_VERSION,
            schema_location=ctx.schema.location or "",
            base_url=ctx.config.base_url or "",
            created_at=format_timestamp(time.time()),
        )
        entries: list[Entry] = []
    else:
        manifest, entries = loaded
    manifest.auth_identities.update(identities)

    # Observation keys per `(kind, operation)` bucket, and buckets that hold their singleton entry (auth_required, 405).
    recorded_observations: dict[tuple[Kind, str], set[str]] = {}
    recorded_singletons: set[tuple[Kind, str]] = set()
    for entry in entries:
        bucket = (entry.kind, entry.operation)
        if entry.observation_keys:
            recorded_observations.setdefault(bucket, set()).update(entry.observation_keys)
        else:
            recorded_singletons.add(bucket)

    next_id = max((entry.id for entry in entries), default=0) + 1
    for pending in writer.drain():
        bucket = (pending.kind, pending.operation)
        if pending.observation_keys:
            covered = recorded_observations.setdefault(bucket, set())
            new_keys = [key for key in pending.observation_keys if key not in covered]
            if not new_keys:
                continue
            covered.update(new_keys)
        else:
            if bucket in recorded_singletons:
                continue
            recorded_singletons.add(bucket)
            new_keys = []
        entries.append(
            Entry(
                id=next_id,
                kind=pending.kind,
                operation=pending.operation,
                request=pending.request,
                observation_keys=new_keys,
            )
        )
        next_id += 1

    entries = _enforce_per_operation_cap(entries)

    try:
        write(directory, manifest, _sanitize_entries(entries, ctx))
    except OSError:
        pass


def _sanitize_entries(entries: list[Entry], ctx: EngineContext) -> list[Entry]:
    """Strip configured sensitive fields from each entry's request before persistence."""
    return [
        replace(entry, request=sanitize_request(entry.request, ctx.config.output.sanitization)) for entry in entries
    ]


def _enforce_per_operation_cap(entries: list[Entry]) -> list[Entry]:
    """Drop the oldest entries per `(kind, operation)` bucket beyond `_MAX_ENTRIES_PER_OPERATION`."""
    by_bucket: dict[tuple[Kind, str], list[Entry]] = {}
    for entry in entries:
        by_bucket.setdefault((entry.kind, entry.operation), []).append(entry)
    kept: list[Entry] = []
    for bucket_entries in by_bucket.values():
        if len(bucket_entries) <= _MAX_ENTRIES_PER_OPERATION:
            kept.extend(bucket_entries)
            continue
        bucket_entries.sort(key=lambda entry: entry.id, reverse=True)
        kept.extend(bucket_entries[:_MAX_ENTRIES_PER_OPERATION])
    kept.sort(key=lambda entry: entry.id)
    return kept


def _verify(ctx: EngineContext, entry: Entry) -> _Outcome:
    try:
        operation = ctx.schema.find_operation_by_label(entry.operation)
    except (InvalidSchema, RefResolutionError):
        # The run reports the schema error; keep the entry until the operation loads again
        return _Outcome.SKIPPED
    if operation is None:
        return _Outcome.CONTRADICTED
    if entry.kind is Kind.ERROR_FEEDBACK:
        return _verify_error_feedback(ctx, entry, operation)
    if entry.kind is Kind.AUTH_REQUIRED:
        return _verify_auth_required(ctx, entry, operation)
    return _verify_method_not_allowed(ctx, entry, operation)


def _verify_error_feedback(ctx: EngineContext, entry: Entry, operation: APIOperation) -> _Outcome:
    if ctx.error_feedback is None:
        return _Outcome.SKIPPED
    result = _replay(ctx, entry, operation)
    if result is None:
        return _Outcome.SKIPPED
    case, response = result
    observations = parse_observations(operation=operation, case=case, response=response)
    if not observations:
        return _Outcome.CONTRADICTED
    for observation in observations:
        ctx.error_feedback.record(observation)
    return _Outcome.CONFIRMED


def _verify_auth_required(ctx: EngineContext, entry: Entry, operation: APIOperation) -> _Outcome:
    if ctx.error_feedback is None:
        return _Outcome.SKIPPED
    case = _build_case(operation, entry.request)
    if case is None:
        return _Outcome.SKIPPED
    response_without_auth = _send_without_auth(ctx, case, operation)
    if response_without_auth is None:
        return _Outcome.SKIPPED
    if not operation.schema.classify_status(response_without_auth.status_code).is_auth_failure:
        return _Outcome.CONTRADICTED

    recorder = ScenarioRecorder(label="cache-auth-replay", config=ctx.config.output)
    recorder.record_case(case=case)
    recorder.record_response(case_id=case.id, response=response_without_auth)

    operation.schema.record_runtime_observations(
        store=ctx.error_feedback,
        recorder=recorder,
        case=case,
        response=response_without_auth,
        transport_kwargs=ctx.get_transport_kwargs(operation=operation),
    )

    observations = ctx.error_feedback.observations(
        operation_label=operation.label,
        location=ParameterLocation.PATH,
    )
    if any(observation.kind is ObservationKind.REQUIRES_AUTHENTICATION for observation in observations):
        return _Outcome.CONFIRMED
    # 401/403 still present but no configured scheme recovered. Keep the entry; the user may fix credentials later.
    return _Outcome.SKIPPED


def _verify_method_not_allowed(ctx: EngineContext, entry: Entry, operation: APIOperation) -> _Outcome:
    result = _replay(ctx, entry, operation)
    if result is None:
        return _Outcome.SKIPPED
    _, response = result
    if response.status_code != 405:
        return _Outcome.CONTRADICTED
    ctx.supervisor.restore_method_not_allowed_skip(operation.label)
    return _Outcome.CONFIRMED


def _build_case(operation: APIOperation, request: Request) -> Case | None:
    """`None` when a cached request has a body but no media type the operation accepts unambiguously."""
    body = request.body if request.body is not None else NOT_SET
    try:
        return operation.Case(
            # Persisted methods come from `case.method`, so the loaded value is an `HttpMethod`.
            method=cast("HttpMethod", request.method),
            path_parameters=request.path_parameters,
            query=request.query,
            headers=request.headers,
            cookies=request.cookies,
            body=body,
            media_type=request.media_type,
        )
    except IncorrectUsage:
        return None


def _replay(ctx: EngineContext, entry: Entry, operation: APIOperation) -> tuple[Case, Response] | None:
    case = _build_case(operation, entry.request)
    if case is None:
        return None
    # Cached requests are stored without credentials; a reply without them could wrongly drop the entry.
    try:
        apply_configured_auth(case)
    except AuthenticationError:
        return None
    kwargs = ctx.get_transport_kwargs(operation=operation)
    try:
        response = case.call(**kwargs)
    except requests.RequestException:
        return None
    return case, response


def _send_without_auth(ctx: EngineContext, case: Case, operation: APIOperation) -> Response | None:
    """Send `case` via a fresh auth-less session so the inference path can fire on 401/403."""
    from schemathesis.transport.requests import SameHostRedirectsSession

    kwargs = ctx.get_transport_kwargs(operation=operation).copy()
    session_without_auth = SameHostRedirectsSession()
    session_without_auth.verify = kwargs["verify"]
    if kwargs.get("cert") is not None:
        session_without_auth.cert = kwargs["cert"]
    kwargs["session"] = session_without_auth
    try:
        return case.call(**kwargs)
    except requests.RequestException:
        return None
