from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Mapping, Set
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlsplit

import schemathesis
from schemathesis.core import NOT_SET, SpecificationKind
from schemathesis.core.failures import Failure, is_reproducible_failure
from schemathesis.core.fs import file_exists
from schemathesis.core.output.sanitization import (
    headers_for_output,
    sanitize_cookies,
    sanitize_headers,
    sanitize_query,
    sanitize_raw_query,
    sanitize_value,
    sanitized_copy,
    url_for_output,
)
from schemathesis.core.parameters import (
    CONTAINER_TO_LOCATION,
    RAW_QUERY_STRING_KEY,
    ParameterLocation,
    RawQueryString,
)
from schemathesis.core.result import Ok
from schemathesis.core.storage import atomic_write_text, retry_while_locked
from schemathesis.core.timing import format_timestamp
from schemathesis.core.transforms import UNRESOLVABLE, deepclone
from schemathesis.core.transport import HttpMethod
from schemathesis.core.validation import is_sendable_header
from schemathesis.engine import Status
from schemathesis.reporting.crashes.encoding import decode_case_body, encode_case_body, from_json_safe, to_json_safe

if TYPE_CHECKING:
    from schemathesis.config import SanitizationConfig
    from schemathesis.engine.recorder import CheckNode, DroppedConnection, RecordedScenario


CRASH_FORMAT_VERSION = 1
MANIFEST_FILENAME = "manifest.json"
# Recorded in place of a check when the server dropped the connection, so no check ran.
NETWORK_ERROR = "network_error"
# Case IDs from earlier runs that recorded the same failure stay replayable; older ones are dropped to bound file size.
MAX_CASE_ID_ALIASES = 20

_FILENAME_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")


def _slug(text: str) -> str:
    return _FILENAME_NON_ALNUM.sub("_", text).strip("_") or "operation"


def _query_to_dict(query: object, sent_url: str) -> dict[str, Any]:
    """Query parameters by name; a repeated name holds the list of its values."""
    if isinstance(query, Mapping):
        return dict(query)
    # Hooks may replace the query with name-value pairs or a raw string
    pairs = query if isinstance(query, (list, tuple)) else parse_qsl(urlsplit(sent_url).query, keep_blank_values=True)
    output: dict[str, Any] = {}
    for name, value in pairs:
        output.setdefault(name, []).extend(value if isinstance(value, (list, tuple)) else [value])
    return {name: values[0] if len(values) == 1 else values for name, values in output.items()}


def _load_query(data: dict[str, object]) -> dict[str, object]:
    query = from_json_safe(data)
    raw_query = query.get(RAW_QUERY_STRING_KEY)
    # A whole query string goes out as is, not as a parameter; JSON drops the type that marks it.
    if isinstance(raw_query, str):
        query[RAW_QUERY_STRING_KEY] = RawQueryString(raw_query)
    return query


def _crash_filename(operation: str, check_name: str, fingerprint: str) -> str:
    return f"{_slug(operation)}_{check_name}_{fingerprint}.json"


def _failure_fingerprint(failure: Failure) -> str:
    return _fingerprint(f"{type(failure).__name__}|{failure.operation}|{failure._unique_key}")


def _network_error_fingerprint(recorder: RecordedScenario, operation: str, error: DroppedConnection) -> str:
    # The output reports one error of each type per label, so each of them has its own crash file.
    return _fingerprint(f"{error.error_type}|{recorder.label}|{operation}")


def _fingerprint(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()[:8]


@dataclass(slots=True)
class CrashManifest:
    """Run-level metadata for a crash directory: format version, schema location, base URL, TLS verification."""

    format_version: int
    schemathesis_version: str
    schema_location: str
    base_url: str
    created_at: str
    # `None` for manifests written before the setting was recorded.
    tls_verify: bool | str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrashManifest:
        format_version = data["format_version"]
        if not isinstance(format_version, int) or format_version != CRASH_FORMAT_VERSION:
            raise ValueError(f"Unsupported format_version: {format_version!r}")
        return cls(
            format_version=format_version,
            schemathesis_version=data["schemathesis_version"],
            schema_location=data["schema_location"],
            base_url=data["base_url"],
            created_at=data["created_at"],
            tls_verify=data.get("tls_verify"),
        )


@dataclass(slots=True)
class CrashCheck:
    """A check that failed on a step, with its message."""

    name: str
    status: str
    message: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrashCheck:
        return cls(name=data["name"], status=data["status"], message=data["message"])


@dataclass(slots=True)
class CrashLink:
    """A stateful link: how a step's parameters were extracted from the previous response."""

    operation_id: str
    parameters: dict[str, str]
    # The link's `requestBody` definition (dict/list/expression), re-evaluated against the live response on replay.
    request_body: Any = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"operationId": self.operation_id, "parameters": self.parameters}
        if self.request_body is not None:
            result["requestBody"] = self.request_body
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrashLink:
        return cls(
            operation_id=data["operationId"], parameters=data["parameters"], request_body=data.get("requestBody")
        )


@dataclass(slots=True)
class CrashStep:
    """One request/response in a recorded scenario, with everything needed to replay it."""

    method: HttpMethod
    url: str
    url_template: str
    request_headers: dict[str, str]
    # `None` when the server dropped the connection.
    response_status: int | None
    response_headers: dict[str, str]
    response_body: str
    link: CrashLink | None
    checks: list[CrashCheck]
    meta: dict[str, Any] | None
    path: str = ""
    path_parameters: dict[str, Any] = field(default_factory=dict)
    query: dict[str, Any] = field(default_factory=dict)
    case_headers: dict[str, Any] = field(default_factory=dict)
    cookies: dict[str, Any] = field(default_factory=dict)
    case_body: Any = NOT_SET
    media_type: str | None = None
    # Content types picked for multipart parts by property name; None when nothing was picked, or in older crash files.
    multipart_content_types: dict[str, str] | None = None
    # Index of the recorded parent step this link extracts from, not always the previous one; None at root.
    parent_index: int | None = None
    # The configured identity that sent this step; None when no named identity did, or in older crash files.
    auth_identity: str | None = None
    # The step's operation label; None in older crash files, which are looked up by path and method.
    operation: str | None = None
    # A custom check sent this request with `ctx.send`; replay re-runs the check, which sends it again.
    sent_by_check: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "url": self.url,
            "url_template": self.url_template,
            "headers": self.request_headers,
            "response": {
                "status_code": self.response_status,
                "headers": self.response_headers,
                "body": self.response_body,
            }
            if self.response_status is not None
            else None,
            "link": self.link.to_dict() if self.link is not None else None,
            "checks": [asdict(c) for c in self.checks],
            "meta": to_json_safe(self.meta),
            "path": self.path,
            "path_parameters": to_json_safe(self.path_parameters),
            "query": to_json_safe(self.query),
            "case_headers": to_json_safe(self.case_headers),
            "cookies": to_json_safe(self.cookies),
            "case_body": encode_case_body(self.case_body),
            "media_type": self.media_type,
            "multipart_content_types": self.multipart_content_types,
            "parent_index": self.parent_index,
            "auth_identity": self.auth_identity,
            "operation": self.operation,
            "sent_by_check": self.sent_by_check,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrashStep:
        response = data["response"] or {"status_code": None, "body": ""}
        return cls(
            method=data["method"],
            url=data["url"],
            url_template=data["url_template"],
            request_headers=data["headers"],
            response_status=response["status_code"],
            response_headers=response.get("headers", {}),
            response_body=response["body"],
            link=CrashLink.from_dict(data["link"]) if data.get("link") is not None else None,
            checks=[CrashCheck.from_dict(c) for c in data["checks"]],
            meta=from_json_safe(data.get("meta")),
            path=data.get("path", ""),
            path_parameters=from_json_safe(data.get("path_parameters", {})),
            query=_load_query(data.get("query", {})),
            case_headers=from_json_safe(data.get("case_headers", {})),
            cookies=from_json_safe(data.get("cookies", {})),
            case_body=decode_case_body(data["case_body"]) if "case_body" in data else NOT_SET,
            media_type=data.get("media_type"),
            multipart_content_types=data.get("multipart_content_types"),
            parent_index=data.get("parent_index"),
            auth_identity=data.get("auth_identity"),
            operation=data.get("operation"),
            sent_by_check=data.get("sent_by_check", False),
        )


@dataclass(slots=True)
class CrashFile:
    """A single failing check and the full request sequence that reproduces it."""

    operation: str
    method: HttpMethod
    path_template: str
    fingerprint: str
    case_id: str
    code_sample: str
    sequence: list[CrashStep]
    # Case IDs that earlier runs printed for the same failure, oldest first.
    aliases: list[str] = field(default_factory=list)

    def filename(self) -> str:
        terminal = self.sequence[-1]
        check_name = terminal.checks[0].name if terminal.checks else "unknown"
        return _crash_filename(self.operation, check_name, self.fingerprint)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "method": self.method,
            "path_template": self.path_template,
            "fingerprint": self.fingerprint,
            "case_id": self.case_id,
            "code_sample": self.code_sample,
            "sequence": [step.to_dict() for step in self.sequence],
            "aliases": self.aliases,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrashFile:
        sequence = [CrashStep.from_dict(step) for step in data["sequence"]]
        if not sequence:
            raise ValueError("CrashFile must have at least one step")
        return cls(
            operation=data["operation"],
            method=data["method"],
            path_template=data["path_template"],
            fingerprint=data["fingerprint"],
            case_id=data["case_id"],
            code_sample=data["code_sample"],
            sequence=sequence,
            aliases=data.get("aliases", []),
        )


class CrashWriter:
    __slots__ = ("_directory", "_written")

    def __init__(self, *, directory: Path) -> None:
        self._directory = directory
        self._written: set[str] = set()

    def open(self, *, schema_location: str, base_url: str, tls_verify: bool | str | None = True) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        manifest = CrashManifest(
            format_version=CRASH_FORMAT_VERSION,
            schemathesis_version=schemathesis.__version__,
            schema_location=_recorded_location(schema_location, self._directory),
            base_url=base_url,
            created_at=format_timestamp(time.time()),
            tls_verify=tls_verify,
        )
        atomic_write_text(self._directory / MANIFEST_FILENAME, json.dumps(asdict(manifest), indent=2))

    def write(self, crash: CrashFile, *, overwrite: bool = False) -> None:
        filename = crash.filename()
        # Write each crash once per run so its stored case_id matches the run's output.
        if filename in self._written and not overwrite:
            return
        path = self._directory / filename
        try:
            previous = CrashFile.from_dict(json.loads(path.read_text()))
        except (OSError, KeyError, TypeError, ValueError):
            previous_case_ids = []
        else:
            previous_case_ids = [*previous.aliases, previous.case_id]
        aliases = [case_id for case_id in previous_case_ids if case_id != crash.case_id][-MAX_CASE_ID_ALIASES:]
        atomic_write_text(path, json.dumps(replace(crash, aliases=aliases).to_dict(), indent=2))
        self._written.add(filename)

    def has_written_all(self, *, recorder: RecordedScenario, failing_case_id: str) -> bool:
        """Whether this run already wrote a crash for every failure of the case."""
        operation = recorder.cases[failing_case_id].value.operation.label
        dropped = _dropped_connection(recorder, failing_case_id)
        if dropped is not None:
            fingerprint = _network_error_fingerprint(recorder, operation, dropped)
            return _crash_filename(operation, NETWORK_ERROR, fingerprint) in self._written
        for name, dropped in _checks_with_dropped_requests(recorder, failing_case_id):
            fingerprint = _network_error_fingerprint(recorder, operation, dropped)
            if _crash_filename(operation, name, fingerprint) not in self._written:
                return False
        for check in _reproducible_checks(recorder, failing_case_id):
            assert check.failure_info is not None
            failure = check.failure_info.failure
            # A crash that includes other cases may be filed under one of their operations.
            if failure.related_case_ids():
                return False
            if _crash_filename(operation, check.name, _failure_fingerprint(failure)) not in self._written:
                return False
        return True

    def remove_by_operation(self, operation: str, *, checks: Set[str]) -> None:
        """Remove crash files of `operation` recorded for any of `checks`."""
        for path in self._directory.glob("*.json"):
            if path.name == MANIFEST_FILENAME:
                continue
            try:
                crash = CrashFile.from_dict(json.loads(path.read_text()))
            except (OSError, KeyError, TypeError, ValueError):
                continue
            if crash.operation == operation and any(check.name in checks for check in crash.sequence[-1].checks):
                try:
                    retry_while_locked(partial(path.unlink, missing_ok=True))
                except PermissionError:
                    # Healing is best-effort: a file still locked after the budget is left for the next run.
                    continue

    def remove_files(self, filenames: set[str]) -> None:
        for filename in filenames:
            try:
                (self._directory / filename).unlink()
            except FileNotFoundError:
                pass


def schema_crash_directory(crashes_directory: Path, schema_location: str) -> Path:
    """Crash files of each schema location live in their own subdirectory, so runs against other APIs keep them."""
    return crashes_directory / hashlib.sha256(_schema_key(schema_location).encode()).hexdigest()[:12]


def move_crashes_to_schema_directory(crashes_directory: Path, schema_directory: Path, schema_location: str) -> None:
    """Move crash files that older versions kept directly in the crashes directory into their schema's subdirectory."""
    manifest = load_manifest(crashes_directory)
    if manifest is None or _schema_key(manifest.schema_location) != _schema_key(schema_location):
        return
    schema_directory.mkdir(parents=True, exist_ok=True)
    for path in crashes_directory.glob("*.json"):
        path.replace(schema_directory / path.name)


def recorded_schema_location(directory: Path, manifest: CrashManifest) -> str:
    # URLs, and schema files that older versions recorded relative to the working directory, load as recorded.
    candidate = directory / manifest.schema_location
    return str(candidate.resolve()) if file_exists(str(candidate)) else manifest.schema_location


def _schema_key(schema_location: str) -> str:
    # An absolute path keeps one schema file apart from same-named files elsewhere.
    return str(Path(schema_location).resolve()) if file_exists(schema_location) else schema_location


def _recorded_location(schema_location: str, directory: Path) -> str:
    # Schema files are recorded relative to the crash directory, so replay finds them from anywhere in any checkout.
    if not file_exists(schema_location):
        return schema_location
    try:
        return Path(os.path.relpath(Path(schema_location).resolve(), directory.resolve())).as_posix()
    except ValueError:
        # Paths on different Windows drives have no relative form.
        return _schema_key(schema_location)


def load_manifest(directory: Path) -> CrashManifest | None:
    manifest_path = directory / MANIFEST_FILENAME
    try:
        return CrashManifest.from_dict(json.loads(manifest_path.read_text()))
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def _reproducible_checks(recorder: RecordedScenario, case_id: str) -> list[CheckNode]:
    return [
        check
        for check in recorder.checks.get(case_id, [])
        if check.status == Status.FAILURE
        and check.failure_info is not None
        and is_reproducible_failure(check.failure_info.failure)
    ]


def _dropped_connection(recorder: RecordedScenario, case_id: str) -> DroppedConnection | None:
    interaction = recorder.interactions.get(case_id)
    return interaction.dropped_connection if interaction is not None else None


def _checks_with_dropped_requests(recorder: RecordedScenario, case_id: str) -> list[tuple[str, DroppedConnection]]:
    """Names of the checks that failed because the server dropped a request they sent."""
    return [
        (check.name, check.dropped_connection)
        for check in recorder.checks.get(case_id, [])
        if check.dropped_connection is not None
    ]


def build_crashes_from_recorder(
    *,
    recorder: RecordedScenario,
    failing_case_id: str,
    sanitization: SanitizationConfig,
) -> list[CrashFile]:
    """Build one `CrashFile` per failing check on the terminal case, or one for its dropped connection.

    A check whose own request was dropped has no failure; replay runs it again on the terminal case.
    """
    failing_checks = _reproducible_checks(recorder, failing_case_id)
    dropped = _dropped_connection(recorder, failing_case_id)
    dropped_by_check = _checks_with_dropped_requests(recorder, failing_case_id)
    if not failing_checks and dropped is None and not dropped_by_check:
        return []

    # Some failures (e.g. use-after-free) need a sibling case the parent chain omits; include those too.
    related_case_ids: list[str] = []
    for check in failing_checks:
        failure_info = check.failure_info
        assert failure_info is not None
        related_case_ids.extend(failure_info.failure.related_case_ids())
    # Replay sends it before the request without a response, as either one may have crashed the server.
    suspect = dropped.suspect if dropped is not None else None
    if suspect is not None:
        related_case_ids.append(suspect.node.value.id)

    chain = [
        recorder.cases[case.id]
        for case in recorder.iter_chain_cases(case_id=failing_case_id, related_case_ids=tuple(related_case_ids))
    ]
    if suspect is not None and suspect.node.value.id not in recorder.cases:
        chain.insert(-1, suspect.node)
    # Map each case to its sequence position so a step can point at the parent its link extracts from.
    index_by_case_id = {node.value.id: position for position, node in enumerate(chain)}

    # Crash files live in the cache; sanitization follows the `output.sanitization` rules.
    enabled = sanitization.enabled

    base_sequence: list[CrashStep] = []
    for index, node in enumerate(chain):
        case = node.value
        case_id = case.id

        interaction = recorder.interactions.get(case_id)
        if suspect is not None and node is suspect.node:
            interaction = suspect.interaction
        if interaction is None or (interaction.response is None and case_id != failing_case_id):
            # A step without a recorded response can't be reproduced; skip the whole scenario.
            return []

        request = interaction.request
        raw_headers = headers_for_output(request.headers, config=sanitization)
        request_headers = {k: v[0] if isinstance(v, list) else v for k, v in raw_headers.items()}
        request_url = url_for_output(request.uri, config=sanitization)

        response = interaction.response
        response_status: int | None = None
        response_headers: dict[str, str] = {}
        response_body = ""
        if response is not None:
            response_status = response.status_code
            raw_response_headers = headers_for_output(response.headers, config=sanitization)
            response_headers = {k: v[0] if v else "" for k, v in raw_response_headers.items()}
            response_body = response.text_lossy()

        link: CrashLink | None = None
        if index > 0 and node.transition is not None:
            transition = node.transition
            link_parameters: dict[str, str] = {}
            for container_name, parameter_dict in transition.parameters.items():
                location = CONTAINER_TO_LOCATION[container_name]
                for parameter_name, extracted in parameter_dict.items():
                    # Values the run could not extract or send were generated, so replay keeps them as recorded.
                    if (
                        isinstance(extracted.value, Ok)
                        and extracted.value.ok() not in (None, UNRESOLVABLE)
                        and (container_name != "headers" or is_sendable_header(parameter_name, extracted.value.ok()))
                    ):
                        link_parameters[f"{location.value}.{parameter_name}"] = extracted.definition
            extracted_body = transition.request_body
            request_body = (
                extracted_body.definition
                if extracted_body is not None
                and isinstance(extracted_body.value, Ok)
                and extracted_body.value.ok() is not UNRESOLVABLE
                else None
            )
            link = CrashLink(operation_id=transition.id, parameters=link_parameters, request_body=request_body)

        base_url = case.operation.base_url or ""
        url_template = url_for_output(case.operation.schema.build_url_template(case, base_url), config=sanitization)

        meta_dict = case.meta.to_dict() if case.meta is not None else None
        if meta_dict is not None and enabled:
            # Typed copies of the case's parameters contain the same credentials as the case itself.
            raw_containers = deepclone(meta_dict["raw_containers"])
            for location, container in raw_containers.items():
                if location == ParameterLocation.HEADER.name and isinstance(container, dict):
                    sanitize_headers(container, config=sanitization)
                elif location == ParameterLocation.COOKIE.name and isinstance(container, dict):
                    raw_containers[location] = sanitize_cookies(container, config=sanitization)
                elif location == ParameterLocation.QUERY.name:
                    raw_containers[location] = sanitize_raw_query(container, config=sanitization)
                else:
                    sanitize_value(container, config=sanitization)
            meta_dict["raw_containers"] = raw_containers

        case_path_parameters = dict(case.path_parameters)
        case_query = _query_to_dict(case.query, request.uri)
        case_cookies = dict(case.cookies)
        if enabled:
            sanitize_value(case_path_parameters, config=sanitization)
            case_cookies = sanitize_cookies(case_cookies, config=sanitization)
            case_query = cast("dict[str, Any]", sanitize_query(case_query, config=sanitization))
        case_headers = dict(case.headers)
        case_headers = headers_for_output(case_headers, config=sanitization)
        case_body = case.body
        # A JSON body can be rooted at a dict or a list; both may contain sensitive values.
        if isinstance(case_body, (dict, list)):
            # The command in the same file has the SOAP envelope unmasked, and replay needs its credentials.
            is_soap = case.operation.schema.specification.kind is SpecificationKind.SOAP
            case_body = (
                sanitized_copy(case_body, config=sanitization) if enabled and not is_soap else deepclone(case_body)
            )

        base_sequence.append(
            CrashStep(
                method=case.method,
                url=request_url,
                url_template=url_template,
                request_headers=request_headers,
                response_status=response_status,
                response_headers=response_headers,
                response_body=response_body,
                link=link,
                checks=[],
                meta=meta_dict,
                path=case.path,
                path_parameters=case_path_parameters,
                query=case_query,
                case_headers=case_headers,
                cookies=case_cookies,
                case_body=case_body,
                media_type=case.media_type,
                multipart_content_types=case.multipart_content_types,
                parent_index=index_by_case_id.get(node.parent_id) if node.parent_id is not None else None,
                auth_identity=case.auth_identity,
                operation=case.operation.label,
            )
        )

    terminal_case = chain[-1].value
    if dropped is not None:
        label = terminal_case.operation.label
        base_sequence[-1].checks = [CrashCheck(name=NETWORK_ERROR, status=Status.ERROR.value, message=dropped.message)]
        return [
            CrashFile(
                operation=label,
                method=terminal_case.method,
                path_template=terminal_case.path,
                fingerprint=_network_error_fingerprint(recorder, label, dropped),
                case_id=terminal_case.id,
                code_sample=terminal_case.as_reproduction_command(headers=base_sequence[-1].request_headers),
                sequence=base_sequence,
            )
        ]
    crashes: list[CrashFile] = []
    for name, error in dropped_by_check:
        label = terminal_case.operation.label
        checks = [CrashCheck(name=name, status=Status.ERROR.value, message=error.message)]
        crashes.append(
            CrashFile(
                operation=label,
                method=terminal_case.method,
                path_template=terminal_case.path,
                fingerprint=_network_error_fingerprint(recorder, label, error),
                case_id=terminal_case.id,
                code_sample=terminal_case.as_reproduction_command(headers=base_sequence[-1].request_headers),
                sequence=[*base_sequence[:-1], replace(base_sequence[-1], checks=checks)],
            )
        )
    for check in failing_checks:
        failure_info = check.failure_info
        assert failure_info is not None
        sequence = [replace(step) for step in base_sequence]
        failure = failure_info.failure
        sent_case_ids = set(failure.sent_case_ids)
        for step, node in zip(sequence, chain, strict=True):
            step.sent_by_check = node.value.id in sent_case_ids
        sequence[-1].checks = [
            CrashCheck(
                name=check.name,
                status=check.status.value,
                message=str(failure_info.failure),
            )
        ]
        crashes.append(
            CrashFile(
                operation=terminal_case.operation.label,
                method=terminal_case.method,
                path_template=terminal_case.path,
                fingerprint=_failure_fingerprint(failure_info.failure),
                case_id=terminal_case.id,
                code_sample=failure_info.code_sample,
                sequence=sequence,
            )
        )
    return crashes
