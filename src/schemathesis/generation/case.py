from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, TypeVar, assert_never, cast
from urllib.parse import urlsplit

import jsonschema_rs
from jsonschema_rs import Validator

from schemathesis.auths import (
    apply_configured_auth,
    drop_credentials_unused_with,
    reauth_and_replay,
    reauth_state_for,
    without_credentials,
)
from schemathesis.checks import (
    CheckContext,
    CheckFunction,
    ResponseCheck,
    SentRequest,
    as_check_function,
    class_based_checks_for,
    implements_method,
    load_all_checks,
    validate,
)
from schemathesis.core import NOT_SET, Body, NotSet, media_types
from schemathesis.core.errors import IncorrectUsage
from schemathesis.core.failures import (
    Failure,
    FailureGroup,
    LabeledResponse,
    as_reported_failure,
    failure_report_title,
    format_failures,
    labeled_command,
)
from schemathesis.core.jsonschema import make_validator
from schemathesis.core.output.sanitization import sanitize_cookies, sanitize_headers, sanitize_query, sanitized_copy
from schemathesis.core.parameters import (
    CONTAINER_TO_LOCATION,
    ParameterLocation,
    QueryParameters,
    ValueSource,
    normalize_params,
    params_by_name,
    plain_str_values,
)
from schemathesis.core.transforms import deepclone
from schemathesis.core.transport import HttpMethod, Response, prepare_urlencoded
from schemathesis.core.validation import has_invalid_characters, is_latin_1_encodable
from schemathesis.engine.run import PhaseName
from schemathesis.generation import generate_random_case_id
from schemathesis.generation.meta import CaseMetadata
from schemathesis.generation.overrides import Override, snapshot_components
from schemathesis.hooks import (
    GLOBAL_HOOK_DISPATCHER,
    HookContext,
    dispatch_after_call,
    dispatch_after_network_error,
    dispatch_before_call,
)
from schemathesis.transport.prepare import (
    base_url_from_request_url,
    drops_auth,
    merge_params,
    prepare_path,
    prepend_query,
)
from schemathesis.transport.request_values import choose_request_values
from schemathesis.transport.serialization import contains_binary

if TYPE_CHECKING:
    import httpx
    import httpx2
    import requests
    import requests.auth
    import werkzeug
    from requests.structures import CaseInsensitiveDict
    from werkzeug.test import TestResponse

    from schemathesis.auths import AuthStorage, CacheEntry, GeneratedCredential
    from schemathesis.engine.recorder import ScenarioRecorder
    from schemathesis.generation import GenerationMode
    from schemathesis.schemas import APIOperation


def _default_headers() -> CaseInsensitiveDict:
    from requests.structures import CaseInsensitiveDict

    return CaseInsensitiveDict()


_NOTSET_HASH = 0x7F3A9B2C


OperationT = TypeVar("OperationT", bound="APIOperation")


@dataclass
class Case(Generic[OperationT]):
    """Generated test case data for a single API operation."""

    operation: OperationT
    method: HttpMethod
    """HTTP verb (`GET`, `POST`, etc.)"""
    path: str
    """Path template from schema (e.g., `/users/{user_id}`)"""
    id: str
    """Random ID sent in headers for log correlation"""
    path_parameters: dict[str, Any]
    """Generated path variables (e.g., `{"user_id": "123"}`)"""
    headers: CaseInsensitiveDict
    """Generated HTTP headers"""
    cookies: dict[str, Any]
    """Generated cookies"""
    query: dict[str, Any]
    """Generated query parameters"""
    # No body by default; `None` cannot mark that, since `null` is a valid payload.
    body: Body
    """Generated request body"""
    media_type: str | None
    """Media type from OpenAPI schema (e.g., "multipart/form-data")"""
    multipart_content_types: dict[str, str] | None
    """Selected content types for multipart form properties (e.g., {"image": "image/png"})"""

    _meta: CaseMetadata | None

    _auth: requests.auth.AuthBase | None
    _has_explicit_auth: bool
    # Auth passed to the strategy that generated this case; `reapply_auth()` prefers it over global sources.
    _auth_storage: AuthStorage | None
    # Cache entries this case's credentials came from, so a rejected request expires these and not newer ones.
    _cached_credentials: tuple[CacheEntry, ...]
    # WFC auth entry this case ran under, when several are in play.
    _auth_identity: str | None
    # Credentials set by the current WFC auth entry; another entry that takes over replaces them.
    _user_credentials: list[tuple[ParameterLocation, str, Any]]
    # Generated credentials removed because the operation refused every WFC user so far.
    _left_out_credentials: list[tuple[ParameterLocation, str]]
    # Which kind of hook set or removed a header, by lower-case name.
    _header_sources: dict[str, ValueSource]
    # Base URL the latest `call` sent this case to; `None` means the operation's own.
    _base_url: str | None
    # Credentials with a generated value; any other credential comes from the user.
    _generated_credentials: list[GeneratedCredential]
    _initial_components: dict
    _is_metadata_frozen: bool

    __slots__ = (
        "operation",
        "method",
        "path",
        "id",
        "path_parameters",
        "headers",
        "cookies",
        "query",
        "body",
        "media_type",
        "multipart_content_types",
        "_meta",
        "_auth",
        "_has_explicit_auth",
        "_auth_storage",
        "_cached_credentials",
        "_auth_identity",
        "_user_credentials",
        "_left_out_credentials",
        "_header_sources",
        "_base_url",
        "_generated_credentials",
        "_initial_components",
        "_is_metadata_frozen",
    )

    def __init__(
        self,
        operation: OperationT,
        method: HttpMethod,
        path: str,
        *,
        id: str | None = None,
        path_parameters: dict[str, Any] | None = None,
        headers: CaseInsensitiveDict | None = None,
        cookies: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Body = NOT_SET,
        media_type: str | None = None,
        multipart_content_types: dict[str, str] | None = None,
        meta: CaseMetadata | None = None,
        _auth: requests.auth.AuthBase | None = None,
        _has_explicit_auth: bool = False,
    ) -> None:
        # Bypass modification tracking during initialization
        object.__setattr__(self, "operation", operation)
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "id", id if id is not None else generate_random_case_id())
        object.__setattr__(self, "path_parameters", path_parameters if path_parameters is not None else {})
        object.__setattr__(self, "headers", headers if headers is not None else _default_headers())
        object.__setattr__(self, "cookies", cookies if cookies is not None else {})
        object.__setattr__(self, "query", query if query is not None else {})
        object.__setattr__(self, "body", body)
        object.__setattr__(self, "media_type", media_type)
        object.__setattr__(self, "multipart_content_types", multipart_content_types)
        object.__setattr__(self, "_meta", meta)
        object.__setattr__(self, "_auth", _auth)
        object.__setattr__(self, "_has_explicit_auth", _has_explicit_auth)
        object.__setattr__(self, "_auth_storage", None)
        object.__setattr__(self, "_cached_credentials", ())
        object.__setattr__(self, "_auth_identity", None)
        object.__setattr__(self, "_user_credentials", [])
        object.__setattr__(self, "_left_out_credentials", [])
        object.__setattr__(self, "_header_sources", {})
        object.__setattr__(self, "_base_url", None)
        object.__setattr__(self, "_generated_credentials", [])
        object.__setattr__(self, "_initial_components", snapshot_components(self))
        object.__setattr__(self, "_is_metadata_frozen", False)

        if self._meta is not None:
            self._init_hashes()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Case):
            return NotImplemented

        return (
            self.operation == other.operation
            and self.method == other.method
            and self.path == other.path
            and self.path_parameters == other.path_parameters
            and self.headers == other.headers
            and self.cookies == other.cookies
            and self.query == other.query
            and self.body == other.body
            and self.media_type == other.media_type
        )

    def __setattr__(self, name: str, value: Any) -> None:
        """Track modifications to containers for metadata revalidation."""
        # `None` means no values, as in the constructor; only in a body it is a value, `null`.
        if value is None and name != "body" and name in CONTAINER_TO_LOCATION:
            value = _default_headers() if name == "headers" else {}
        object.__setattr__(self, name, value)

        if name in CONTAINER_TO_LOCATION and self._meta is not None:
            location = CONTAINER_TO_LOCATION[name]
            self._meta.mark_dirty(location)
            # Rehash now so later in-place edits are detected
            self._meta.update_validated_hash(location, self._hash_container(value))

    @property
    def _override(self) -> Override:
        return Override.from_components(self._initial_components, self)

    def __repr__(self) -> str:
        # Test runners log cases via `repr`; mask credentials like the reproduction command.
        sanitization = self.operation.schema.config.output.sanitization
        output = f"{self.__class__.__name__}("
        first = True
        for name in ("path_parameters", "headers", "cookies", "query", "body"):
            value = getattr(self, name)
            if name != "body" and not value:
                continue
            if value is not None and not isinstance(value, NotSet):
                if sanitization.enabled and name == "query":
                    value = sanitize_query(value, config=sanitization)
                elif sanitization.enabled and isinstance(value, (Mapping, list)):
                    value = dict(value) if isinstance(value, Mapping) else value
                    if isinstance(value, dict) and name == "headers":
                        sanitize_headers(value, config=sanitization)
                    elif isinstance(value, dict) and name == "cookies":
                        value = sanitize_cookies(value, config=sanitization)
                    else:
                        value = sanitized_copy(value, config=sanitization)
                if first:
                    first = False
                else:
                    output += ", "
                output += f"{name}={value!r}"
        return f"{output})"

    def __hash__(self) -> int:
        return self.operation.schema.hash_case(self)

    def _repr_pretty_(self, *args: Any, **kwargs: Any) -> None: ...

    def get_container(self, location: ParameterLocation) -> dict[str, Any] | CaseInsensitiveDict | Body | None:
        """Return the value container for a parameter location; `None` for unknown locations."""
        # Hand-rolled chain, since hot check and generation paths query it per parameter.
        match location:
            case ParameterLocation.QUERY:
                return self.query
            case ParameterLocation.HEADER:
                return self.headers
            case ParameterLocation.PATH:
                return self.path_parameters
            case ParameterLocation.COOKIE:
                return self.cookies
            case ParameterLocation.BODY:
                return self.body
            case ParameterLocation.UNKNOWN:
                return None
            case _:
                assert_never(location)

    def _init_hashes(self) -> None:
        """Initialize hash tracking in metadata for generated components only."""
        assert self._meta is not None
        for location in self._meta.components:
            value = self.get_container(location)
            if location in self._meta._initial_hashes:
                hash_value = self._meta._initial_hashes[location]
            else:
                hash_value = self._hash_container(value)
            self._meta.update_validated_hash(location, hash_value)
            # Wire-form hash, so revalidation can tell whether the container is still the generated value
            self._meta._initial_hashes[location] = hash_value
            # Wire-form values, so revalidation can spot per key what a hook overwrote and validate the live value
            if isinstance(value, Mapping):
                self._meta._initial_containers.setdefault(location, dict(value))

    def _sync_validated_hashes(self) -> None:
        """Take the current containers as the modification baseline for the generated components."""
        if self._meta is None:
            return
        for location in self._meta.components:
            self._meta.update_validated_hash(location, self._hash_container(self.get_container(location)))

    def _get_header(self, name: str) -> Any:
        """Value of a header in any letter case; hooks and auth providers may replace `headers` with a plain `dict`."""
        from requests.structures import CaseInsensitiveDict

        return CaseInsensitiveDict(self.headers).get(name)

    def _record_hook_headers(self, before: Mapping[str, Any], source: ValueSource) -> None:
        """Remember the headers that a hook changed, given the ones the case had `before` it."""
        for name in changed_headers(before, self.headers):
            # A data generation hook may send the case itself, so its changes can come after those of `before_call`.
            if source is ValueSource.BEFORE_CALL_HOOK or name not in self._header_sources:
                self._header_sources[name] = source

    def _without_hook_headers(self, headers: Mapping[str, Any]) -> dict[str, Any]:
        """Session or passed `headers` that hooks leave in effect.

        A `before_call` hook overrides all of them, a data generation hook only the configured ones.
        """
        if not self._header_sources:
            return dict(headers)
        configured = self.operation.schema.config.headers_for(operation=self.operation)
        in_effect = {}
        for name, value in headers.items():
            source = self._header_sources.get(name.lower())
            if source is None or (source is ValueSource.DATA_GENERATION_HOOK and configured.get(name) != value):
                in_effect[name] = value
        return in_effect

    @property
    def _left_out_header(self) -> str | None:
        """Name of the required header this case is sent without; one set by a hook is sent, even if it is invalid."""
        name = self._meta.left_out_header if self._meta is not None else None
        if self._meta is None or name is None:
            return None
        value = self._get_header(name)
        return name if value is None or value == self._meta._left_out_value else None

    def _record_starting_state(self) -> None:
        """Take the containers as they are now as the case's starting state, not as edits to the generated values.

        Auth and configured overrides are written after generation; without this, the first `meta` read
        revalidates them and can relabel a negative case (e.g. "Missing `Authorization`") as positive.
        """
        assert self._meta is not None
        self._sync_validated_hashes()
        for location in list(self._meta._dirty):
            self._meta.clear_dirty(location)
        name = self._meta.left_out_header
        if name is not None:
            self._meta._left_out_value = self._get_header(name)

    def _mark_modified_containers(self) -> None:
        """Detect in-place modifications by comparing container hashes."""
        if self._meta is None:
            return

        # Only generated components are tracked
        for location in self._meta.components:
            last_hash = self._meta._last_validated_hashes[location]
            value = self.get_container(location)
            current_hash = self._hash_container(value)

            if current_hash != last_hash:
                self._meta.mark_dirty(location)

    def _revalidate_metadata(self) -> None:
        assert self._meta and self._meta.is_dirty()
        self.operation.schema.revalidate_case_metadata(self)

    def _is_valid_component(
        self,
        location: ParameterLocation,
        value: Any,
        validator_cls: type[Validator],
    ) -> bool:
        from requests.structures import CaseInsensitiveDict

        if location == ParameterLocation.BODY:
            if isinstance(value, NotSet) or value is None or self.media_type is None or contains_binary(value):
                return False
            alternative = self.operation.get_body_for_media_type(self.media_type)
            if alternative is None:
                return False
            return make_validator(alternative.validation_schema, validator_cls).is_valid(value)
        container = getattr(self.operation, location.container_name)
        if isinstance(value, CaseInsensitiveDict):
            value = dict(value)
        if isinstance(value, dict):
            value = plain_str_values(value)
        return make_validator(container.validation_schema, validator_cls).is_valid(value)

    def _hash_container(self, value: object) -> int:
        """Hash a container's current state, nested values included, to detect modifications."""
        if isinstance(value, NotSet):
            return _NOTSET_HASH
        # JSON-shaped containers hash via canonical JSON in Rust, which beats recursive hashing on deep nesting.
        # Other mappings, like case-insensitive headers, take the same path through a plain copy.
        plain = dict(value) if isinstance(value, Mapping) and type(value) is not dict else value
        if type(plain) is dict or type(plain) is list:
            try:
                return hash((type(value), jsonschema_rs.canonical.json.to_string(plain)))
            except (TypeError, ValueError):
                pass
        if isinstance(value, Mapping):
            return hash(
                (
                    type(value),
                    tuple(sorted(((k, self._hash_container(v)) for k, v in value.items()), key=lambda x: str(x[0]))),
                )
            )
        if isinstance(value, (list, tuple)):
            return hash((type(value), tuple(self._hash_container(item) for item in value)))
        if isinstance(value, (int, float)):
            # `hash(-1) == hash(-2)`
            return hash((type(value), repr(value)))
        return hash((type(value), value))

    @property
    def meta(self) -> CaseMetadata | None:
        """Get metadata, revalidating if components were modified."""
        # Skip revalidation if metadata is frozen (e.g., during request preparation)
        if not self._is_metadata_frozen:
            self._mark_modified_containers()
            if self._meta and self._meta.is_dirty():
                self._revalidate_metadata()
        return self._meta

    @property
    def generation_mode(self) -> GenerationMode | None:
        """Whether the data is meant to match the schema (`positive`) or to violate it (`negative`).

        Edits to the case change it the way checks see them. `None` for a case built by hand.
        """
        meta = self.meta
        return meta.generation.mode if meta is not None else None

    def freeze_metadata(self) -> None:
        object.__setattr__(self, "_is_metadata_frozen", True)

    def settle_metadata(self) -> None:
        """Fix metadata to the values about to be sent; later edits no longer revalidate it.

        Reporters read sent cases from other threads, so a sent case must never revalidate on read.
        """
        self._mark_modified_containers()
        if self._meta and self._meta.is_dirty():
            self._revalidate_metadata()
        self.freeze_metadata()

    def derive(
        self,
        *,
        headers: CaseInsensitiveDict | None = None,
        query: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        keep_auth: bool = False,
    ) -> Case[OperationT]:
        """Copy this case's request data under a fresh id.

        Containers not passed are copied. Auth stays behind unless `keep_auth` is set, so a request
        derived to probe the API never inherits the original's credentials by accident.
        """
        meta = self.meta
        derived = Case(
            operation=self.operation,
            method=self.method,
            path=self.path,
            path_parameters=self.path_parameters.copy(),
            headers=headers if headers is not None else self.headers.copy(),
            cookies=cookies if cookies is not None else self.cookies.copy(),
            query=query if query is not None else deepclone(self.query),
            body=self.body.copy() if isinstance(self.body, (list, dict)) else self.body,
            media_type=self.media_type,
            multipart_content_types=self.multipart_content_types,
            meta=meta.copy() if meta is not None else None,
        )
        derived._header_sources = self._header_sources.copy()
        if keep_auth:
            derived._auth = self._auth
            derived._has_explicit_auth = self._has_explicit_auth
            derived._auth_storage = self._auth_storage
            derived._cached_credentials = self._cached_credentials
            derived._auth_identity = self._auth_identity
            derived._user_credentials = self._user_credentials
            derived._left_out_credentials = self._left_out_credentials
        return derived

    @property
    def auth_identity(self) -> str | None:
        """Name of the auth entry this case was sent with, when several are configured."""
        return self._auth_identity

    def reapply_auth(self) -> None:
        """Re-apply the configured auth that set this case's credentials.

        Call it before sending a case generated earlier. Schemathesis reuses the cached token until it is older
        than `refresh_interval`, then fetches a new one. Cases without configured auth stay unchanged.
        """
        if self._has_explicit_auth:
            apply_configured_auth(self)

    @property
    def formatted_path(self) -> str:
        """Path template with variables substituted (e.g., /users/{user_id} -> /users/123)."""
        return prepare_path(self.path, self.path_parameters)

    def as_curl_command(
        self, headers: Mapping[str, Any] | None = None, verify: bool = True, *, base_url: str | None = None
    ) -> str:
        """Generate a curl command that reproduces this test case.

        Args:
            headers: Additional headers to include in the command.
            verify: When `False`, adds the `--insecure` flag.
            base_url: Base URL the request was sent to. Defaults to the one passed to `call`, then the schema's.

        """
        return self.operation.schema.as_curl_command(self, headers=headers, verify=verify, base_url=base_url)

    def as_reproduction_command(
        self, headers: Mapping[str, Any] | None = None, verify: bool = True, *, base_url: str | None = None
    ) -> str:
        """Command that reproduces this test case in the schema's own tooling, e.g. curl for HTTP APIs."""
        return self.operation.schema.as_reproduction_command(self, headers=headers, verify=verify, base_url=base_url)

    def as_transport_kwargs(self, base_url: str | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
        return self.operation.schema.as_transport_kwargs(self, base_url=base_url, headers=headers)

    def _take_hook_options(
        self,
        kwargs: dict[str, Any],
        headers: dict[str, Any] | None,
        params: Mapping[str, Any] | str | None,
        cookies: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, Mapping[str, Any] | str | None, dict[str, Any] | None]:
        """Move `headers`, `params` and `cookies` a hook left in `kwargs` to this case, over the same ones in `call`."""
        if added := kwargs.pop("headers", None):
            self.headers.update(added)
            headers = {**(headers or {}), **added}
        if added := kwargs.pop("cookies", None):
            self.cookies.update(added)
            cookies = {**(cookies or {}), **added}
        if added := normalize_params(kwargs.pop("params", None)):
            added = params_by_name(added)
            # A hook can leave a query string in place of the generated parameters.
            self.query = cast("dict[str, Any]", merge_params(normalize_params(self.query), added))
            if isinstance(params, Mapping):
                params = {name: value for name, value in params.items() if name not in added}
        return headers, params, cookies

    def call(
        self,
        base_url: str | None = None,
        session: requests.Session | werkzeug.Client | None = None,
        headers: dict[str, Any] | None = None,
        params: QueryParameters | None = None,
        cookies: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Send an HTTP request with this test case's data, without validating the response.

        Use it when you validate the response separately.

        Args:
            base_url: Override the schema's base URL.
            session: Reuse an existing requests session, or a `werkzeug.Client` for WSGI applications.
                TLS verification follows the `tls-verify` option, not `session.verify`; use
                `schema.config.update(tls_verify=False)` to disable it.
            headers: Additional headers.
            params: Additional query parameters, in any form `requests` accepts.
            cookies: Additional cookies.
            **kwargs: Additional transport-level arguments. Pass `auth=None` to send the request without
                the case's credentials and `session.auth`.

        """
        hook_context = HookContext(operation=self.operation)
        # Werkzeug clients have no default headers.
        drop_credentials_unused_with(
            self,
            headers={**getattr(session, "headers", {}), **(headers or {})},
            cookies=cookies or {},
            session=session,
            auth=kwargs.get("auth"),
        )
        # Revalidation reacts only to edits a `before_call` hook makes, not to auth/overrides applied earlier in place.
        self._sync_validated_hashes()
        before = dict(self.headers)
        dispatch_before_call(GLOBAL_HOOK_DISPATCHER, context=hook_context, case=self, kwargs=kwargs)
        self._record_hook_headers(before, ValueSource.BEFORE_CALL_HOOK)
        if headers:
            headers = self._without_hook_headers(headers)

        session = kwargs.pop("session", session)
        base_url = kwargs.pop("base_url", base_url)
        headers, params, cookies = self._take_hook_options(kwargs, headers, normalize_params(params), cookies)

        self.settle_metadata()
        object.__setattr__(self, "_base_url", base_url)

        if self.operation.app is not None:
            kwargs.setdefault("app", self.operation.app)
        transport_ = self.operation.schema.get_transport(kwargs.get("app", self.operation.schema.app))
        sent = self._without_credentials() if drops_auth(kwargs) else self
        try:
            response = transport_.send(
                sent,
                session=session,
                base_url=base_url,
                headers=headers,
                params=params,
                cookies=cookies,
                **kwargs,
            )
        except IncorrectUsage:
            # Configuration errors - don't add reproduction code
            raise
        except Exception as exc:
            import requests

            # Add reproduction code for check failures and app errors (e.g., ASGI/WSGI internal errors)
            verify = kwargs.get("verify", True)
            try:
                # No request reproduces a failed application startup
                if not transport_._is_startup_error(exc):
                    network_session = session if isinstance(session, requests.Session) else None
                    values = choose_request_values(
                        sent, session=network_session, headers=headers, params=params, cookies=cookies
                    )
                    sent_headers = values.headers_with_cookies() if cookies else values.added_headers
                    curl = sent._with_sent_query(values.query).as_reproduction_command(
                        headers=sent_headers, verify=verify
                    )
                    exc.add_note(f"\nReproduce with:\n\n    {curl}")
            except Exception:
                # Curl generation can fail for the same reason, e.g. a malformed path template; keep the original error
                pass
            # Notify hooks about network-level failures (connection errors, timeouts, etc.)
            request = getattr(exc, "request", None)
            if isinstance(request, requests.PreparedRequest):
                dispatch_after_network_error(
                    GLOBAL_HOOK_DISPATCHER,
                    self.operation.schema.hooks,
                    context=hook_context,
                    case=self,
                    request=request,
                )
            raise
        dispatch_after_call(
            GLOBAL_HOOK_DISPATCHER, self.operation.schema.hooks, context=hook_context, case=self, response=response
        )
        return response

    def _without_credentials(self) -> Case[OperationT]:
        """Copy of this case under the same id for requests that go out without credentials."""
        anonymous = without_credentials(self)
        anonymous.id = self.id
        object.__setattr__(anonymous, "_base_url", self._base_url)
        # Checks tell values set by the user from generated ones.
        object.__setattr__(anonymous, "_initial_components", self._initial_components)
        return anonymous

    def _with_sent_query(self, query: Mapping[str, Any] | str | None) -> Case[OperationT]:
        """Copy of this case with the query its request was sent with."""
        if not query:
            return self
        sent = self.derive(query={}, keep_auth=True)
        # Text is sent as it is, while other values are written the way the schema declares.
        object.__setattr__(sent, "query", prepend_query("", query))
        object.__setattr__(sent, "_base_url", self._base_url)
        return sent

    def validate_response(
        self,
        response: Response | httpx.Response | httpx2.Response | requests.Response | TestResponse,
        checks: Sequence[CheckFunction | ResponseCheck] | None = None,
        additional_checks: Sequence[CheckFunction | ResponseCheck] | None = None,
        excluded_checks: list[CheckFunction] | None = None,
        headers: dict[str, Any] | None = None,
        transport_kwargs: dict[str, Any] | None = None,
        recorder: ScenarioRecorder | None = None,
    ) -> None:
        """Validate a response against the API schema and built-in checks.

        Args:
            response: Response to validate.
            checks: Explicit set of checks to run.
            additional_checks: Additional custom checks to run.
            excluded_checks: Built-in checks to skip.
            headers: Headers used in the original request.
            transport_kwargs: Transport arguments used in the original request.
            recorder: Recorder for stateful check context (case/response lookups).

        """
        __tracebackhide__ = True
        import requests
        from requests.structures import CaseInsensitiveDict

        # Checks may not be loaded yet, e.g. in non-Schemathesis tests that construct `Case` by hand
        load_all_checks()

        # A followed redirect is visible only on the response as the client returned it.
        original, response = response, Response.from_any(response)
        sent_base_url = _sent_base_url(self, original, transport_kwargs)

        phase = PhaseName.from_str(self.meta.phase.name.value) if self.meta is not None else None
        config = self.operation.schema.config.checks_config_for(
            operation=self.operation, phase=phase.value if phase is not None else None
        )
        class_based_checks = class_based_checks_for(self.operation.schema)
        # Checks that re-send the request must reach the server that responded, even when the schema names none.
        if (
            sent_base_url is not None
            and self.operation.app is None
            and not (transport_kwargs and "app" in transport_kwargs)
        ):
            transport_kwargs = {**(transport_kwargs or {}), "base_url": sent_base_url}
        auth = None
        case = self
        if transport_kwargs:
            if "params" in transport_kwargs:
                transport_kwargs = {**transport_kwargs, "params": normalize_params(transport_kwargs["params"])}
            auth = transport_kwargs.get("auth")
            session = transport_kwargs.get("session")
            # A session sends its own credentials with every request.
            if drops_auth(transport_kwargs):
                case = self._without_credentials()
            elif auth is None and isinstance(session, requests.Session):
                auth = session.auth
        # A check instance passed explicitly replaces the one built from the registry for the same class.
        explicit_names = {
            type(check).__name__
            for check in [*(checks or []), *(additional_checks or [])]
            if implements_method(check, "after_response")
        }
        ctx = CheckContext(
            override=case._override,
            auth=auth,
            headers=CaseInsensitiveDict(headers) if headers else None,
            config=config,
            transport_kwargs=transport_kwargs,
            recorder=recorder,
            response_checks=class_based_checks.for_responses(skip=explicit_names),
            phase=phase,
            auth_enforced_operations=class_based_checks.auth_enforced_operations,
            optional_checks=self.operation.schema.specification.optional_checks,
        )
        if not checks:
            # Default set: built-ins enabled in config + max_response_time + response checks.
            checks = list(ctx.internals.checks)
        selected = [
            as_check_function(check)
            for check in list(checks) + list(additional_checks or [])
            if check not in set(excluded_checks or [])
        ]

        sent: list[SentRequest] = []

        def on_failure(name: str, collected: set[Failure], failure: Failure) -> None:
            collected.add(failure)
            # Several failures of one check share the requests it sent.
            sent.extend(request for request in ctx.internals.sent if request not in sent)

        failures = validate(
            case=case,
            response=response,
            ctx=ctx,
            checks=selected,
            on_failure=on_failure,
        )
        if failures:
            # Same order on every run and in the CLI report
            _failures = sorted(failures)
            message = failure_report_title(_failures) + "\n"
            curl = case._with_sent_query(response._query).as_reproduction_command(
                headers=dict(response.request.headers), verify=response.verify, base_url=sent_base_url
            )
            for request in sent:
                command = request.case._with_sent_query(request.response._query).as_reproduction_command(
                    headers=dict(request.response.request.headers), verify=request.response.verify
                )
                curl += "\n" + labeled_command(command, request.label)
            responses = [
                LabeledResponse(response),
                *(LabeledResponse(request.response, request.label) for request in sent),
            ]
            message += format_failures(
                case_id=None,
                response=responses[-1].response,
                response_label=responses[-1].label,
                failures=_failures,
                curl=curl,
                config=self.operation.schema.config.output,
                earlier_responses=responses[:-1],
            )
            message += "\n\n"
            # An `AssertionError`, so Hypothesis shrinks the input instead of stopping at the first failure
            group = as_reported_failure(FailureGroup(_failures, message))
            raise group from None

    def call_and_validate(
        self,
        base_url: str | None = None,
        session: requests.Session | werkzeug.Client | None = None,
        headers: dict[str, Any] | None = None,
        checks: Sequence[CheckFunction | ResponseCheck] | None = None,
        additional_checks: Sequence[CheckFunction | ResponseCheck] | None = None,
        excluded_checks: list[CheckFunction] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Send an HTTP request and validate the response.

        Args:
            base_url: Override the schema's base URL.
            session: Reuse an existing requests session, or a `werkzeug.Client` for WSGI applications.
                TLS verification follows the `tls-verify` option, not `session.verify`; use
                `schema.config.update(tls_verify=False)` to disable it.
            headers: Additional headers to send.
            checks: Explicit set of checks to run.
            additional_checks: Additional custom checks to run.
            excluded_checks: Built-in checks to skip.
            **kwargs: Additional transport-level arguments. Pass `auth=None` to send the request without
                the case's credentials and `session.auth`.

        """
        __tracebackhide__ = True
        if "params" in kwargs:
            # Checks look for explicitly passed credentials here too.
            kwargs["params"] = normalize_params(kwargs["params"])
        call_kwargs = dict(kwargs)
        response = self.call(base_url, session, headers, **call_kwargs)
        # Replay before validation so checks see the recovered response, not the stale-token 401.
        if not drops_auth(call_kwargs):
            response = reauth_and_replay(
                self,
                response,
                reauth_state_for(self),
                lambda: self.call(base_url, session, headers, **call_kwargs),
            )
        transport_kwargs = dict(kwargs)
        if base_url is not None:
            transport_kwargs["base_url"] = base_url
        if session is not None:
            transport_kwargs.setdefault("session", session)
        if headers is not None:
            transport_kwargs.setdefault("headers", dict(headers))
        self.validate_response(
            response,
            checks,
            headers=headers,
            additional_checks=additional_checks,
            excluded_checks=excluded_checks,
            transport_kwargs=transport_kwargs,
        )
        return response


def _sent_base_url(
    case: Case,
    response: Response | httpx.Response | httpx2.Response | requests.Response | TestResponse,
    transport_kwargs: dict[str, Any] | None,
) -> str | None:
    """Base URL `response` was requested from, or `None` when only the schema's base URL is known."""
    if transport_kwargs and transport_kwargs.get("base_url"):
        return transport_kwargs["base_url"]
    if case._base_url is not None:
        return case._base_url
    if (
        case.operation.app is not None
        or (transport_kwargs and "app" in transport_kwargs)
        or urlsplit(case.operation.base_url or "").netloc
    ):
        return None
    request_url: object
    if isinstance(response, Response):
        request_url = response.request.url
    else:
        # A followed redirect replaces the request; the chain starts with the one the case was sent as.
        first = response.history[0] if response.history else response
        request_url = first.request.url
    if request_url is None:
        return None
    return base_url_from_request_url(case, str(request_url))


def changed_headers(before: Mapping[str, Any], after: Mapping[str, Any]) -> set[str]:
    """Lower-case names of headers that were added, replaced or removed."""
    after = dict(after)
    return {name.lower() for name in {*before, *after} if before.get(name, NOT_SET) != after.get(name, NOT_SET)}


def adjust_urlencoded_payload(case: Case) -> None:
    if media_types.is_form_urlencoded(case.media_type):
        case.body = prepare_urlencoded(case.body)


def find_invalid_headers(headers: Mapping) -> Generator[tuple[str, str], None, None]:
    for name, value in headers.items():
        if not is_latin_1_encodable(value) or has_invalid_characters(name, value):
            yield name, value
