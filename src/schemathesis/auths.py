from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    Protocol,
    Self,
    TypeVar,
    cast,
    overload,
    runtime_checkable,
)

from schemathesis.core.errors import AuthenticationError, IncorrectUsage, SchemathesisError
from schemathesis.core.marks import Mark
from schemathesis.core.parameters import ParameterLocation, parameter_key, params_by_name
from schemathesis.core.transport import (
    RequestSettings,
    StatusClass,
    decode_lossy,
    find_header,
    has_header,
    load_json_lossy,
    parse_set_cookie,
    split_cookie_header,
)
from schemathesis.filters import FilterSet, FilterValue, MatcherFunc, RegexValue, attach_filter_chain
from schemathesis.generation.meta import negated_parameters
from schemathesis.transport import is_asgi_app

if TYPE_CHECKING:
    import requests.auth
    import werkzeug
    from werkzeug.datastructures import Headers

    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.core.time_budget import TimeBudget
    from schemathesis.core.transport import Response
    from schemathesis.generation.case import Case
    from schemathesis.generation.overrides import Override
    from schemathesis.python.asgi import ASGIApp
    from schemathesis.schemas import APIOperation, BaseSchema

DEFAULT_REFRESH_INTERVAL = 300
# Consecutive failed re-logins before the breaker trips and disables reauth for the run.
REAUTH_BREAKER_THRESHOLD = 3
# Consecutive failed token fetches before a caching provider stops hammering the login endpoint.
TOKEN_FETCH_BREAKER_THRESHOLD = 3
# Seconds a tripped token-fetch breaker waits before letting a single probe through.
TOKEN_FETCH_BREAKER_COOLDOWN = 30.0
AuthStorageMark = Mark["AuthStorage"](attr_name="auth_storage")
Auth = TypeVar("Auth")


@dataclass(slots=True)
class GeneratedCredential:
    """A generated value of a credential that the security requirements of an operation declare."""

    location: ParameterLocation
    name: str
    value: Any
    # Whether only some of the accepted security requirements need it.
    is_alternative: bool
    # Whether a hook may have set it.
    may_be_hooked: bool


@dataclass(slots=True)
class AuthContext:
    """Runtime context passed to authentication providers during token generation.

    Gives providers the current API operation and application instance, for operation-specific tokens or app state.

    Example:
        ```python
        @schemathesis.auth()
        class ContextAwareAuth:
            def get(self, case, context):
                # Access operation details
                if "/admin/" in context.operation.path:
                    return self.get_admin_token()
                else:
                    return self.get_user_token()

            def set(self, case, data, context):
                case.headers = {"Authorization": f"Bearer {data}"}
        ```

    """

    operation: APIOperation
    """API operation currently being processed for authentication."""
    app: Any | None
    """Python application instance (ASGI/WSGI app) when using app integration, `None` otherwise."""
    # The API rejected the cached credentials; a failed re-login must fail, not replay the request with them.
    _reauth: bool = False
    # Credentials obtained by logging in under this context, as opposed to taken from a cache.
    _fetched: set[CacheEntry] = field(default_factory=set, repr=False)


@dataclass(slots=True)
class AuthEndpointResponse:
    """Response from an endpoint that hands out credentials."""

    status_code: int
    text: str
    get_json: Callable[[], object]
    headers: Mapping[str, str] | Headers
    cookies: dict[str, str]


class InProcessAuthRequestError(Exception):
    """An in-process app failed to serve a request for credentials."""

    def __init__(self, interface: Literal["ASGI", "WSGI"], cause: Exception) -> None:
        super().__init__(f"{interface} request failed: {cause}")
        self.interface = interface
        self.cause = cause


def send_auth_request(
    app: object | None,
    *,
    method: str,
    url: str,
    path: str,
    body: str | bytes | None,
    headers: dict[str, str],
    settings: RequestSettings,
    allow_redirects: bool,
    time_budget: TimeBudget,
) -> AuthEndpointResponse:
    """Request credentials from `url` over the network, or from `path` of the in-process `app`.

    Network failures propagate as `requests` raises them; in-process failures raise `InProcessAuthRequestError`.
    """
    if app is None:
        import requests

        with time_budget.limit_request(settings.network_timeout) as timeout:
            response = requests.request(
                method,
                url,
                data=body,
                headers=headers,
                allow_redirects=allow_redirects,
                timeout=timeout,
                verify=settings.verify,
                cert=settings.cert,
                proxies=settings.proxies,
            )
        return _from_requests_response(response)
    if is_asgi_app(app):
        return _send_asgi_auth_request(
            cast("ASGIApp", app),
            method=method,
            path=path,
            body=body,
            headers=headers,
            timeout=settings.timeout,
            allow_redirects=allow_redirects,
            time_budget=time_budget,
        )
    # A call to the application cannot be cut off, only not started.
    time_budget.ensure_time_left()
    return _send_wsgi_auth_request(app, method=method, path=path, body=body, headers=headers)


def _send_asgi_auth_request(
    app: ASGIApp,
    *,
    method: str,
    path: str,
    body: str | bytes | None,
    headers: dict[str, str],
    timeout: float | int | None,
    allow_redirects: bool,
    time_budget: TimeBudget,
) -> AuthEndpointResponse:
    from schemathesis.python import asgi

    try:
        with asgi.get_client(app) as client, time_budget.limit_request(timeout) as limited:
            response = client.request(
                method, path, data=body, headers=headers, allow_redirects=allow_redirects, timeout=limited
            )
    except Exception as exc:
        raise InProcessAuthRequestError("ASGI", exc) from exc
    return _from_requests_response(response)


def _send_wsgi_auth_request(
    app: object, *, method: str, path: str, body: str | bytes | None, headers: dict[str, str]
) -> AuthEndpointResponse:
    from schemathesis.python import wsgi

    try:
        client = wsgi.get_client(app)
        response = client.open(path, method=method, data=body, headers=headers)
        # Decoding stays inside: a body that is not UTF-8 is the app's failure, not a network one.
        text = response.get_data(as_text=True)
    except Exception as exc:
        raise InProcessAuthRequestError("WSGI", exc) from exc
    return AuthEndpointResponse(
        status_code=response.status_code,
        text=text,
        get_json=lambda: response.get_json(force=True, silent=False),
        headers=response.headers,
        cookies=parse_set_cookie(response.headers.getlist("Set-Cookie")),
    )


def _from_requests_response(response: requests.Response) -> AuthEndpointResponse:
    return AuthEndpointResponse(
        status_code=response.status_code,
        text=decode_lossy(response.content, response.encoding),
        get_json=lambda: load_json_lossy(response.content, response.encoding),
        headers=response.headers,
        cookies=response.cookies.get_dict(),
    )


CacheKeyFunction = Callable[["Case", "AuthContext"], str | int]


@runtime_checkable
class AuthProvider(Generic[Auth], Protocol):
    """Protocol for implementing custom authentication in API tests."""

    def get(self, case: Case, ctx: AuthContext, /) -> Auth | None:
        """Obtain authentication data for the test case.

        Args:
            case: Generated test case requiring authentication.
            ctx: Authentication state and configuration.

        Returns:
            Authentication data (e.g., token, credentials) or `None`.

        """
        ...  # pragma: no cover

    def set(self, case: Case, data: Auth, ctx: AuthContext, /) -> None:
        """Apply authentication data to the test case.

        Args:
            case: Test case to modify.
            data: Authentication data from the `get` method.
            ctx: Authentication state and configuration.

        """
        ...  # pragma: no cover


# Compared by identity: `data` is whatever a provider returned, and two logins may return equal values.
@dataclass(eq=False)
class CacheEntry(Generic[Auth]):
    data: Auth
    expires: float


@dataclass
class RequestsAuth(Generic[Auth]):
    """Provider that sets auth data via `requests` auth instance."""

    auth: requests.auth.AuthBase

    def get(self, case: Case, _: AuthContext) -> Auth | None:
        if _should_skip_auth_for_negative_testing(case, "Authorization", ParameterLocation.HEADER):
            return None
        return self.auth  # type: ignore[return-value]

    def set(self, case: Case, _: Auth, __: AuthContext) -> None:
        case._auth = self.auth


@dataclass
class CachingAuthProvider(Generic[Auth]):
    provider: AuthProvider
    refresh_interval: int = DEFAULT_REFRESH_INTERVAL
    cache_entry: CacheEntry[Auth] | None = None
    # Injectable to simplify testing
    timer: Callable[[], float] = time.monotonic
    # Statuses that invalidate the cache and refetch on the next request; `None` is the unauthenticated status.
    retry_on: list[int] | None = None
    _refresh_lock: threading.Lock = field(default_factory=threading.Lock)
    _fetch_failures: dict[str | int | None, int] = field(default_factory=dict)
    _fetch_disabled_until: dict[str | int | None, float] = field(default_factory=dict)
    # Error that tripped the breaker, shown while its cooldown lasts.
    _fetch_errors: dict[str | int | None, str] = field(default_factory=dict)

    def get(self, case: Case, context: AuthContext) -> Auth | None:
        __tracebackhide__ = True
        try:
            cache_entry = self._get_or_fetch(case, context)
        except AuthenticationError:
            last = self._get_cache_entry(case, context)
            # The API may still accept the last credentials, e.g. after a test changed the login password.
            if last is None or context._reauth:
                raise
            cache_entry = last
        case._cached_credentials = (*case._cached_credentials, cache_entry)
        return cache_entry.data

    def _get_or_fetch(self, case: Case, context: AuthContext) -> CacheEntry[Auth]:
        __tracebackhide__ = True
        cache_entry = self._get_cache_entry(case, context)
        if cache_entry is None or self.timer() >= cache_entry.expires:
            with self._refresh_lock:
                cache_entry = self._get_cache_entry(case, context)
                if not (cache_entry is None or self.timer() >= cache_entry.expires):
                    # Another thread updated the cache
                    return cache_entry
                # A dead credential fails every fetch; stop hammering the login endpoint once tripped.
                key = self._fetch_key(case, context)
                disabled_until = self._fetch_disabled_until.get(key)
                if disabled_until is not None:
                    # The message stays constant during the cooldown, so replays report one failure, not one per second.
                    if self.timer() < disabled_until:
                        raise AuthenticationError(
                            self.provider.__class__.__name__,
                            "get",
                            f"Token fetch failed {TOKEN_FETCH_BREAKER_THRESHOLD} times in a row; "
                            f"retrying after a {TOKEN_FETCH_BREAKER_COOLDOWN:.0f}s cooldown\n\n"
                            f"Last error: {self._fetch_errors[key]}",
                        )
                    # The cooldown elapsed, so a transient outage gets one probe.
                    del self._fetch_disabled_until[key]
                # Optional auth exists only inside a higher-level wrapper
                try:
                    data: Auth = self.provider.get(case, context)  # type: ignore[assignment]
                except AuthenticationError as exc:
                    self._note_fetch_failure(key, exc.message)
                    raise
                except Exception as exc:
                    self._note_fetch_failure(key, str(exc))
                    provider_name = self.provider.__class__.__name__
                    raise AuthenticationError(
                        provider_name,
                        "get",
                        str(exc),
                        show_traceback=_has_useful_traceback(exc),
                        include_provider_context=True,
                    ) from exc
                self._fetch_failures.pop(key, None)
                cache_entry = self._set_cache_entry(data, case, context)
                context._fetched.add(cache_entry)
        return cache_entry

    def _fetch_key(self, case: Case, context: AuthContext) -> str | int | None:
        return None

    def _note_fetch_failure(self, key: str | int | None, message: str) -> None:
        count = self._fetch_failures.get(key, 0) + 1
        self._fetch_failures[key] = count
        if count >= TOKEN_FETCH_BREAKER_THRESHOLD:
            self._fetch_disabled_until[key] = self.timer() + TOKEN_FETCH_BREAKER_COOLDOWN
            self._fetch_errors[key] = message

    def _get_cache_entry(self, case: Case, context: AuthContext) -> CacheEntry[Auth] | None:
        return self.cache_entry

    def new_cache_entry(self, data: Auth) -> CacheEntry[Auth]:
        return CacheEntry(data=data, expires=self.timer() + self.refresh_interval)

    def _set_cache_entry(self, data: Auth, case: Case, context: AuthContext) -> CacheEntry[Auth]:
        cache_entry = self.new_cache_entry(data)
        self.cache_entry = cache_entry
        return cache_entry

    def set(self, case: Case, data: Auth, context: AuthContext) -> None:
        self.provider.set(case, data, context)


def _missing_key_function(case: Case, context: AuthContext) -> str:
    # Never used
    raise NotImplementedError


@dataclass
class KeyedCachingAuthProvider(CachingAuthProvider[Auth]):
    cache_by_key: CacheKeyFunction = _missing_key_function
    cache_entries: dict[str | int, CacheEntry[Auth] | None] = field(default_factory=dict)

    def _get_cache_entry(self, case: Case, context: AuthContext) -> CacheEntry[Auth] | None:
        key = self.cache_by_key(case, context)
        return self.cache_entries.get(key)

    def _set_cache_entry(self, data: Auth, case: Case, context: AuthContext) -> CacheEntry[Auth]:
        key = self.cache_by_key(case, context)
        cache_entry = self.new_cache_entry(data)
        self.cache_entries[key] = cache_entry
        return cache_entry

    def _fetch_key(self, case: Case, context: AuthContext) -> str | int | None:
        return self.cache_by_key(case, context)


class _FilterChain(Protocol):
    def apply_to(
        self,
        func: MatcherFunc | None = None,
        *,
        name: FilterValue | None = None,
        name_regex: str | None = None,
        method: FilterValue | None = None,
        method_regex: str | None = None,
        tag: FilterValue | None = None,
        tag_regex: RegexValue | None = None,
        path: FilterValue | None = None,
        path_regex: str | None = None,
        operation_id: FilterValue | None = None,
        operation_id_regex: RegexValue | None = None,
    ) -> Self: ...  # pragma: no cover

    def skip_for(
        self,
        func: MatcherFunc | None = None,
        *,
        name: FilterValue | None = None,
        name_regex: str | None = None,
        method: FilterValue | None = None,
        method_regex: str | None = None,
        tag: FilterValue | None = None,
        tag_regex: RegexValue | None = None,
        path: FilterValue | None = None,
        path_regex: str | None = None,
        operation_id: FilterValue | None = None,
        operation_id_regex: RegexValue | None = None,
    ) -> Self: ...  # pragma: no cover


class FilterableRegisterAuth(_FilterChain, Protocol):
    """Protocol that adds filters to the return value of `register`."""

    def __call__(self, provider_class: type[AuthProvider]) -> type[AuthProvider]: ...  # pragma: no cover


class FilterableApplyAuth(_FilterChain, Protocol):
    """Protocol that adds filters to the return value of `apply`."""

    def __call__(self, test: Callable) -> Callable: ...  # pragma: no cover


class FilterableRequestsAuth(_FilterChain, Protocol):
    """Protocol that adds filters to the return value of `set_from_requests`."""


def _has_useful_traceback(exc: Exception) -> bool:
    # Built-in providers raise Schemathesis errors whose message already states the cause.
    return not isinstance(exc, SchemathesisError)


@dataclass
class SelectiveAuthProvider(Generic[Auth]):
    """Applies auth depending on the configured filters."""

    provider: AuthProvider
    filter_set: FilterSet

    def get(self, case: Case, context: AuthContext) -> Auth | None:
        __tracebackhide__ = True
        if self.filter_set.match(context):
            try:
                return self.provider.get(case, context)
            except AuthenticationError:
                raise
            except Exception as exc:
                # Unwrap caching layers to name the actual provider class
                provider = self.provider
                while isinstance(provider, CachingAuthProvider):
                    provider = provider.provider
                provider_name = provider.__class__.__name__
                raise AuthenticationError(
                    provider_name,
                    "get",
                    str(exc),
                    show_traceback=_has_useful_traceback(exc),
                    include_provider_context=True,
                ) from exc
        return None

    def set(self, case: Case, data: Auth, context: AuthContext) -> None:
        __tracebackhide__ = True
        self.provider.set(case, data, context)


@dataclass
class AuthStorage(Generic[Auth]):
    providers: list[AuthProvider] = field(default_factory=list)

    @property
    def is_defined(self) -> bool:
        return bool(self.providers)

    @overload
    def __call__(
        self,
        *,
        refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
        cache_by_key: CacheKeyFunction | None = None,
        retry_on: list[int] | None = None,
    ) -> FilterableRegisterAuth: ...  # pragma: no cover

    @overload
    def __call__(
        self,
        provider_class: type[AuthProvider],
        *,
        refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
        cache_by_key: CacheKeyFunction | None = None,
        retry_on: list[int] | None = None,
    ) -> FilterableApplyAuth: ...  # pragma: no cover

    def __call__(
        self,
        provider_class: type[AuthProvider] | None = None,
        *,
        refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
        cache_by_key: CacheKeyFunction | None = None,
        retry_on: list[int] | None = None,
    ) -> FilterableRegisterAuth | FilterableApplyAuth:
        if provider_class is not None:
            return self.apply(
                provider_class, refresh_interval=refresh_interval, cache_by_key=cache_by_key, retry_on=retry_on
            )
        return self.auth(refresh_interval=refresh_interval, cache_by_key=cache_by_key, retry_on=retry_on)

    def set_from_requests(self, auth: requests.auth.AuthBase) -> FilterableRequestsAuth:
        """Use `requests` auth instance as an auth provider."""
        filter_set = FilterSet()
        self.providers.append(SelectiveAuthProvider(provider=RequestsAuth(auth), filter_set=filter_set))

        class _FilterableRequestsAuth: ...

        attach_filter_chain(_FilterableRequestsAuth, "apply_to", filter_set.include)
        attach_filter_chain(_FilterableRequestsAuth, "skip_for", filter_set.exclude)

        return _FilterableRequestsAuth  # type: ignore[return-value]

    def _add_provider(
        self,
        *,
        provider_class: type[AuthProvider],
        refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
        cache_by_key: CacheKeyFunction | None = None,
        retry_on: list[int] | None = None,
        filter_set: FilterSet,
    ) -> None:
        if not issubclass(provider_class, AuthProvider):
            raise TypeError(
                f"`{provider_class.__name__}` does not implement the `AuthProvider` protocol. "
                f"Auth providers must have `get` and `set` methods. "
                f"See `schemathesis.AuthProvider` documentation for examples."
            )
        provider: AuthProvider
        instance = provider_class()
        if refresh_interval is not None:
            if cache_by_key is None:
                provider = CachingAuthProvider(instance, refresh_interval=refresh_interval, retry_on=retry_on)
            else:
                provider = KeyedCachingAuthProvider(
                    instance,
                    refresh_interval=refresh_interval,
                    cache_by_key=cache_by_key,
                    retry_on=retry_on,
                )
        else:
            provider = instance
        if not filter_set.is_empty():
            provider = SelectiveAuthProvider(provider, filter_set)
        self.providers.append(provider)

    def auth(
        self,
        *,
        refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
        cache_by_key: CacheKeyFunction | None = None,
        retry_on: list[int] | None = None,
    ) -> FilterableRegisterAuth:
        filter_set = FilterSet()

        def wrapper(provider_class: type[AuthProvider]) -> type[AuthProvider]:
            self._add_provider(
                provider_class=provider_class,
                refresh_interval=refresh_interval,
                filter_set=filter_set,
                cache_by_key=cache_by_key,
                retry_on=retry_on,
            )
            return provider_class

        attach_filter_chain(wrapper, "apply_to", filter_set.include)
        attach_filter_chain(wrapper, "skip_for", filter_set.exclude)

        return wrapper  # type: ignore[return-value]

    def unregister(self) -> None:
        self.providers = []

    def apply(
        self,
        provider_class: type[AuthProvider],
        *,
        refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
        cache_by_key: CacheKeyFunction | None = None,
        retry_on: list[int] | None = None,
    ) -> FilterableApplyAuth:
        filter_set = FilterSet()

        def wrapper(test: Callable) -> Callable:
            if AuthStorageMark.is_set(test):
                raise IncorrectUsage(f"`{test.__name__}` has already been decorated with `apply`.")
            auth_storage = self.__class__()
            AuthStorageMark.set(test, auth_storage)
            auth_storage._add_provider(
                provider_class=provider_class,
                refresh_interval=refresh_interval,
                filter_set=filter_set,
                cache_by_key=cache_by_key,
                retry_on=retry_on,
            )
            return test

        attach_filter_chain(wrapper, "apply_to", filter_set.include)
        attach_filter_chain(wrapper, "skip_for", filter_set.exclude)

        return wrapper  # type: ignore[return-value]

    def set(self, case: Case, context: AuthContext) -> None:
        """Set authentication data on a generated test case."""
        __tracebackhide__ = True
        if not self.is_defined:
            raise IncorrectUsage("No auth provider is defined.")
        for provider in self.providers:
            data: Auth | None = provider.get(case, context)
            if data is not None:
                provider.set(case, data, context)
                case._has_explicit_auth = True
                break


def apply_basic_auth(case: Case, username: str, password: str) -> None:
    from requests.auth import _basic_auth_str

    case.headers["Authorization"] = _basic_auth_str(username, password)
    case._has_explicit_auth = True


def _should_skip_auth_for_negative_testing(case: Case, param_name: str, param_location: ParameterLocation) -> bool:
    negated = [name for name, location in negated_parameters(case.meta) if location == param_location]
    # Header names are case-insensitive, query and cookie names are not.
    return has_header(negated, param_name) if param_location == ParameterLocation.HEADER else param_name in negated


def set_on_generated_case(
    case: Case,
    context: AuthContext,
    auth_storage: AuthStorage | None,
    provided: frozenset[tuple[ParameterLocation, str]] = frozenset(),
    *,
    has_hooks: Callable[[ParameterLocation], bool] | None = None,
) -> None:
    """Set authentication data on a generated case, dropping credentials generated for unused security requirements."""
    from schemathesis.wfc.escalation import escalating_provider

    __tracebackhide__ = True
    schema = case.operation.schema
    generated = _find_generated_credentials(case, provided, has_hooks)
    set_on_case(case, context, auth_storage)
    # Configured auth satisfies one security requirement; random credentials for the others can only get it rejected.
    if case._has_explicit_auth:
        _drop_alternatives(case, [credential for credential in generated if credential.is_alternative])
        case._generated_credentials = [credential for credential in generated if not credential.is_alternative]
        return
    case._generated_credentials = generated
    # Several configured users, but none applied: the operation refused them and is tried without credentials.
    if escalating_provider(schema) is not None and not schema.is_security_param_negated(case):
        declared = schema.alternative_credentials(case.operation, include_required=True)
        left_out = [
            entry
            for entry in _generated_values(case, declared, provided)
            if has_hooks is None or not has_hooks(entry[0])
        ]
        _drop_generated_credentials(case, left_out)
        case._left_out_credentials = [(location, name) for location, name, _ in left_out]


def treat_credentials_as_generated(case: Case, override: Override | None) -> None:
    """Record the credentials of a case rebuilt from a file as generated, except the ones replaced by `override`."""
    provided: set[tuple[ParameterLocation, str]] = set()
    if override is not None:
        provided.update(parameter_key(ParameterLocation.HEADER, name) for name in override.headers)
        header_cookies = split_cookie_header(find_header(override.headers.items(), "Cookie")) or {}
        provided.update((ParameterLocation.COOKIE, name) for name in (*override.cookies, *header_cookies))
        provided.update((ParameterLocation.QUERY, name) for name in override.query)
    case._generated_credentials = _find_generated_credentials(case, frozenset(provided), None)


def _find_generated_credentials(
    case: Case,
    provided: frozenset[tuple[ParameterLocation, str]],
    has_hooks: Callable[[ParameterLocation], bool] | None,
) -> list[GeneratedCredential]:
    schema = case.operation.schema
    alternatives = schema.alternative_credentials(case.operation)
    names = dict.fromkeys([*alternatives, *schema.declared_credentials(case.operation)])
    return [
        GeneratedCredential(
            location=location,
            name=name,
            value=value,
            is_alternative=(location, name) in alternatives,
            may_be_hooked=has_hooks is not None and has_hooks(location),
        )
        for location, name, value in _generated_values(case, list(names), provided)
    ]


def _generated_values(
    case: Case, credentials: list[tuple[ParameterLocation, str]], provided: frozenset[tuple[ParameterLocation, str]]
) -> list[tuple[ParameterLocation, str, Any]]:
    values = []
    for location, name in credentials:
        container = case.get_container(location)
        if (
            parameter_key(location, name) not in provided
            and isinstance(container, MutableMapping)
            and name in container
        ):
            values.append((location, name, container[name]))
    return values


def drop_credentials_unused_with(
    case: Case,
    *,
    headers: Mapping[str, Any],
    cookies: Mapping[str, Any],
    session: requests.Session | werkzeug.Client | None,
    auth: object,
) -> None:
    """Drop generated credentials of security requirements other than the one explicit credentials satisfy.

    Explicit ones are configured headers, the `headers`, `cookies` and `auth` passed to this call, and a login kept in
    `session`.
    """
    schema = case.operation.schema
    alternatives = [credential for credential in case._generated_credentials if credential.is_alternative]
    if not alternatives or schema.is_security_param_negated(case):
        return
    headers = {**schema.config.headers_for(operation=case.operation), **headers}
    if headers or cookies:
        unused = schema.unused_credentials(case.operation, headers, cookies)
        _drop_alternatives(case, [item for item in alternatives if (item.location, item.name) in unused])
    cookie_names = [
        name for location, name in schema.declared_credentials(case.operation) if location == ParameterLocation.COOKIE
    ]
    login_headers, login_cookies = _login_kept_in(session, cookie_names)
    if auth is not None:
        login_headers["Authorization"] = auth
    if login_headers or login_cookies:
        unused = schema.unused_credentials(case.operation, {**headers, **login_headers}, {**cookies, **login_cookies})
        # Hooks may have set the others, and such values are sent next to the login.
        _drop_alternatives(
            case,
            [item for item in alternatives if (item.location, item.name) in unused and not item.may_be_hooked],
        )


def _login_kept_in(
    session: requests.Session | werkzeug.Client | None, cookie_names: list[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Headers and cookies that log in requests sent through `session`, besides its own `headers`."""
    import requests

    if session is None:
        return {}, {}
    if isinstance(session, requests.Session):
        headers = {"Authorization": session.auth} if session.auth is not None else {}
        return headers, dict.fromkeys(name for name in cookie_names if name in session.cookies)
    return {}, dict.fromkeys(name for name in cookie_names if session.get_cookie(name) is not None)


def _drop_alternatives(case: Case, alternatives: list[GeneratedCredential]) -> None:
    _drop_generated_credentials(
        case, [(credential.location, credential.name, credential.value) for credential in alternatives]
    )


def _drop_generated_credentials(case: Case, generated: list[tuple[ParameterLocation, str, Any]]) -> None:
    for location, name, value in generated:
        container = case.get_container(location)
        if isinstance(container, MutableMapping) and container.get(name) is value:
            container.pop(name, None)


def replaceable_login_cookies(case: Case) -> list[str]:
    """Login cookies of `case` that a login kept in the session replaces: generated, unedited and not negated."""
    return [
        credential.name
        for credential in case._generated_credentials
        if credential.location == ParameterLocation.COOKIE
        and not credential.may_be_hooked
        and (case.cookies or {}).get(credential.name) is credential.value
        and not _should_skip_auth_for_negative_testing(case, credential.name, ParameterLocation.COOKIE)
    ]


def set_on_case(case: Case, context: AuthContext, auth_storage: AuthStorage | None) -> None:
    """Set authentication data on this case from the highest-priority auth source that is defined."""
    from schemathesis.transport.prepare import query_by_name

    __tracebackhide__ = True
    meta = case._meta
    left_out = meta.left_out_header if meta is not None else None
    before = case._get_header(left_out) if left_out is not None else None
    with query_by_name(case):
        _set_on_case(case, context, auth_storage)
    if meta is None or left_out is None:
        return
    after = case._get_header(left_out)
    if after != before:
        meta._left_out_value = after


def _set_on_case(case: Case, context: AuthContext, auth_storage: AuthStorage | None) -> None:
    __tracebackhide__ = True
    case._cached_credentials = ()
    if case.operation.is_on_another_host:
        return
    # 1. Programmatic auth
    if auth_storage is not None:
        # Credentials re-applied later must come from the same source.
        case._auth_storage = auth_storage
        if not case.operation.schema.is_security_param_negated(case):
            auth_storage.set(case, context)
        return

    # 2. Generic auth (--auth CLI or [auth.basic] config), for all operations
    basic_auth = case.operation.schema.config.auth_for(operation=case.operation)
    if basic_auth is not None:
        if not _should_skip_auth_for_negative_testing(case, "Authorization", ParameterLocation.HEADER):
            apply_basic_auth(case, *basic_auth)
        return

    if case.operation.schema.auth.is_defined:
        if not case.operation.schema.is_security_param_negated(case):
            case.operation.schema.auth.set(case, context)
        return

    # 3. Spec-specific auth (OpenAPI-aware [auth.openapi.*])
    if case.operation.schema.apply_auth(case, context):
        return

    # 4. Global auth
    if GLOBAL_AUTH_STORAGE.is_defined and not case.operation.schema.is_security_param_negated(case):
        GLOBAL_AUTH_STORAGE.set(case, context)


def set_learned_on_case(case: Case) -> None:
    """Attach credentials for security the schema learned after `case` was generated.

    Values already on the case win: if the credentials would replace any of them, the case is left unchanged.
    """
    from schemathesis.transport.prepare import query_by_name

    if case._has_explicit_auth or case.operation.is_on_another_host:
        return
    schema = case.operation.schema
    # These sources take precedence over the schema's security and were already applied at generation time.
    if schema.config.auth_for(operation=case.operation) is not None or schema.auth.is_defined:
        return
    with query_by_name(case):
        before = credential_containers(case)
        if not schema.apply_auth(case, AuthContext(operation=case.operation, app=case.operation.app)):
            return
        if not _keep_applied_credentials(case, original=before, kept=before):
            case._has_explicit_auth = False


def switch_to_assigned_user(case: Case) -> None:
    """Replace the credentials on `case` if its operation moved to another user after `case` was generated.

    The case is left unchanged if hooks or configured overrides changed its credentials or already set the ones
    the new user sends.
    """
    from schemathesis.wfc.escalation import escalating_provider

    schema = case.operation.schema
    provider = escalating_provider(schema)
    if provider is None or provider.is_assigned(case.operation.label, case.auth_identity):
        return
    # Credentials from another source, or left out on purpose.
    if (case.auth_identity is None and case._has_explicit_auth) or schema.is_security_param_negated(case):
        return
    credentials, left_out = case._user_credentials, case._left_out_credentials
    original = credential_containers(case)
    # Hooks may replace a container with a value that cannot hold credentials.
    if (
        len(original) < len(_CREDENTIAL_LOCATIONS)
        or any(original[location].get(name) is not value for location, name, value in credentials)
        or any(original[location].get(name) is not None for location, name in left_out)
    ):
        return
    identity, has_explicit_auth, cached = case._auth_identity, case._has_explicit_auth, case._cached_credentials
    _drop_generated_credentials(case, credentials)
    kept = credential_containers(case)
    case._auth_identity, case._has_explicit_auth = None, False
    case._user_credentials, case._left_out_credentials = [], []
    # Without credentials, a case that requires them would be taken for an invalid one.
    was_frozen, case._is_metadata_frozen = case._is_metadata_frozen, True
    try:
        set_on_case(case, AuthContext(operation=case.operation, app=case.operation.app), case._auth_storage)
    finally:
        case._is_metadata_frozen = was_frozen
    if not _keep_applied_credentials(case, original=original, kept=kept):
        case._auth_identity, case._has_explicit_auth = identity, has_explicit_auth
        case._user_credentials, case._left_out_credentials = credentials, left_out
        case._cached_credentials = cached


def _keep_applied_credentials(
    case: Case,
    *,
    original: dict[ParameterLocation, dict[str, JsonValue]],
    kept: dict[ParameterLocation, dict[str, JsonValue]],
) -> bool:
    """Keep the credentials just applied to `case`, or restore `original` if they replaced any of the `kept` values."""
    with_auth = credential_containers(case)
    _fill_credential_containers(case, original)
    if any(
        with_auth[location].get(name) != value for location, values in kept.items() for name, value in values.items()
    ):
        return False
    # Edits made after generation must still count as edits once the credentials are added.
    case._mark_modified_containers()
    _fill_credential_containers(case, with_auth)
    case._sync_validated_hashes()
    return True


_CREDENTIAL_LOCATIONS = (ParameterLocation.HEADER, ParameterLocation.QUERY, ParameterLocation.COOKIE)


def credential_containers(case: Case) -> dict[ParameterLocation, dict[str, JsonValue]]:
    containers = {}
    for location in _CREDENTIAL_LOCATIONS:
        container = case.get_container(location)
        if isinstance(container, MutableMapping):
            containers[location] = dict(container)
    return containers


def _fill_credential_containers(case: Case, containers: dict[ParameterLocation, dict[str, JsonValue]]) -> None:
    for location, values in containers.items():
        container = case.get_container(location)
        assert isinstance(container, MutableMapping)
        container.clear()
        container.update(values)


GLOBAL_AUTH_STORAGE: AuthStorage = AuthStorage()
unregister = GLOBAL_AUTH_STORAGE.unregister


def _caching_providers_in(storage: AuthStorage) -> Iterator[CachingAuthProvider]:
    from schemathesis.wfc.escalation import EscalatingAuthProvider

    for provider in storage.providers:
        if isinstance(provider, SelectiveAuthProvider):
            provider = provider.provider
        # Reach into per-identity entries, or reactive reauth finds no cached tokens to refresh.
        if isinstance(provider, EscalatingAuthProvider):
            yield from (entry for entry in provider.providers if isinstance(entry, CachingAuthProvider))
        elif isinstance(provider, CachingAuthProvider):
            yield provider


def apply_configured_auth(case: Case) -> None:
    """Set the credentials a run would send for `case`: auth providers, configured auth or the schema's security.

    A case generated with its own auth storage gets credentials from that storage only.
    """
    set_on_case(case, AuthContext(operation=case.operation, app=case.operation.app), case._auth_storage)


def without_credentials(case: Case) -> Case:
    """Copy `case` without the credentials it carries, including configured ones the schema does not declare."""
    from schemathesis.transport.prepare import query_by_name

    stripped = case.operation.schema.without_credentials(case)
    if not case._has_explicit_auth:
        return stripped
    configured = _configured_credentials(case)
    with query_by_name(stripped):
        containers = [
            (configured.headers, case.headers, stripped.headers),
            (params_by_name(configured.query), params_by_name(case.query), stripped.query),
            (configured.cookies, case.cookies, stripped.cookies),
        ]
        # Values set next to a declared credential, like a tenant header, may be required to reach the auth check.
        if any(name in sent and name not in left for names, sent, left in containers for name in names):
            return stripped
        for names, _, left in containers:
            for name in names:
                left.pop(name, None)
    return stripped


def without_configured_values(case: Case) -> Case:
    """Copy `case` without the header and query values that configured headers and auth set on it."""
    stripped = case.derive()
    for name in case.operation.schema.config.headers_for(operation=case.operation):
        stripped.headers.pop(name, None)
    if case._has_explicit_auth:
        remove_headers_and_query_of(_configured_credentials(case), stripped)
    return stripped


def remove_headers_and_query_of(source: Case, case: Case) -> None:
    """Remove from `case` every header and query parameter that `source` has."""
    from schemathesis.transport.prepare import query_by_name

    for name in source.headers:
        case.headers.pop(name, None)
    with query_by_name(case):
        for name in params_by_name(source.query):
            case.query.pop(name, None)


def copy_without_values(case: Case) -> Case:
    """Copy `case` without headers, cookies and query parameters, so what auth sets on the copy is all it has."""
    empty = case.derive()
    empty.headers.clear()
    empty.cookies.clear()
    if empty.query:
        empty.query = {}
    return empty


def _configured_credentials(case: Case) -> Case:
    """A copy of `case` carrying only what its configured auth sets."""
    from schemathesis.wfc.escalation import escalating_provider

    empty = copy_without_values(case)
    if case.auth_identity is None:
        empty._auth_storage = case._auth_storage
        apply_configured_auth(empty)
        return empty
    # The operation may have moved to another user since.
    escalating = escalating_provider(case.operation.schema)
    assert escalating is not None
    provider = escalating.provider_for(case.auth_identity)
    context = AuthContext(operation=case.operation, app=case.operation.app)
    provider.set(empty, provider.get(empty, context), context)
    return empty


def refresh_auth(case: Case, context: AuthContext | None = None) -> bool:
    """Replace the cached credentials `case` was sent with; tell whether logins under `context` obtained all new ones.

    The cache may already hold newer credentials, which another case obtained; those are used without a login.
    """
    if context is None:
        context = AuthContext(operation=case.operation, app=case.operation.app, _reauth=True)
    for cache_entry in case._cached_credentials:
        # Each provider logs in at most once per context.
        if cache_entry not in context._fetched:
            # Expire without dropping, so a failed refetch can fall back to the last credentials.
            cache_entry.expires = -math.inf
    set_on_case(case, context, case._auth_storage)
    return context._fetched.issuperset(case._cached_credentials)


@dataclass(slots=True)
class ReauthState:
    """Reactive-reauth state shared across worker threads."""

    retry_on_statuses: frozenset[int]
    reauth_count: int = 0
    # Set when the breaker trips; stops further reauth attempts.
    disabled: bool = False
    # A re-login failed at least once (for reporting).
    login_failed: bool = False
    _consecutive_failures: int = 0
    # Operations, each with the user it was sent as, whose retry status survived a successful re-login, so the status
    # is not about the token.
    _token_independent: set[tuple[str, str | None]] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def should_retry(self, statuses: set[int], label: str, identity: str | None = None) -> bool:
        return (
            not self.retry_on_statuses.isdisjoint(statuses)
            and not self.disabled
            and (label, identity) not in self._token_independent
        )

    def note_refresh_failure(self) -> None:
        with self._lock:
            self.login_failed = True
            self._consecutive_failures += 1
            if self._consecutive_failures >= REAUTH_BREAKER_THRESHOLD:
                self.disabled = True

    def note_replay(self, statuses: set[int], label: str, identity: str | None = None, *, succeeded: bool) -> None:
        with self._lock:
            self._consecutive_failures = 0
            if succeeded:
                self.reauth_count += 1
            elif not self.retry_on_statuses.isdisjoint(statuses):
                self._token_independent.add((label, identity))


def _retry_on_statuses_in(storage: AuthStorage, schema: BaseSchema) -> set[int]:
    statuses: set[int] = set()
    for provider in _caching_providers_in(storage):
        if provider.retry_on is None:
            statuses.add(schema.status_code_for(StatusClass.UNAUTHENTICATED))
        else:
            statuses.update(provider.retry_on)
    return statuses


def compute_retry_on_statuses(schema: BaseSchema) -> frozenset[int]:
    """Union of `retry_on` across configured dynamic schemes, `@auth` providers and logins the run set up; empty means off."""
    statuses: set[int] = set()
    for scheme in schema.config.auth.dynamic.schemes.values():
        statuses.update(scheme.retry_on)
    statuses.update(_retry_on_statuses_in(schema.auth, schema))
    statuses.update(_retry_on_statuses_in(GLOBAL_AUTH_STORAGE, schema))
    # Credentials the run obtained itself, e.g. by signing up.
    for provider in schema.security_auth_providers():
        if isinstance(provider, CachingAuthProvider) and provider.retry_on is not None:
            statuses.update(provider.retry_on)
    return frozenset(statuses)


def reauth_state_for(case: Case) -> ReauthState:
    """Fresh reauth state for one call of `case`, adding `retry_on` of the auth the case was generated with."""
    schema = case.operation.schema
    statuses = schema.reauth_retry_statuses
    if case._auth_storage is not None:
        statuses |= _retry_on_statuses_in(case._auth_storage, schema)
    return ReauthState(retry_on_statuses=statuses)


def reauth_and_replay(case: Case, response: Response, state: ReauthState, replay: Callable[[], Response]) -> Response:
    """Refresh auth and send the request again via `replay` if `response` signals an expired token.

    Newer cached credentials are tried first; if the API rejects them too, a login and one more replay follow.
    Return the last replay, or `response` when nothing was refreshed; negated-security cases keep their expected 401.
    """
    schema = case.operation.schema
    # `retry_on` may name the HTTP status or the one the body reports, e.g. an unauthenticated GraphQL error in a 200
    if not (
        case._has_explicit_auth
        and state.should_retry(
            {response.status_code, schema.response_status_code(response)}, case.operation.label, case.auth_identity
        )
        and not schema.is_security_param_negated(case)
    ):
        return response
    context = AuthContext(operation=case.operation, app=case.operation.app, _reauth=True)
    while True:
        try:
            logged_in = refresh_auth(case, context)
        except AuthenticationError:
            state.note_refresh_failure()
            return response
        try:
            response = replay()
        except Exception:
            # Replay could not complete (e.g. transport error); keep the response we already have.
            return response
        status_code = schema.response_status_code(response)
        statuses = {response.status_code, status_code}
        if logged_in:
            succeeded = schema.classify_status(status_code) is StatusClass.SUCCESS
            state.note_replay(statuses, case.operation.label, case.auth_identity, succeeded=succeeded)
            return response
        # Rejected credentials from the cache say nothing about the operation.
        if not state.should_retry(statuses, case.operation.label, case.auth_identity):
            return response


def auth(
    *,
    refresh_interval: int | None = DEFAULT_REFRESH_INTERVAL,
    cache_by_key: CacheKeyFunction | None = None,
    retry_on: list[int] | None = None,
) -> FilterableRegisterAuth:
    """Register a dynamic authentication provider for APIs with expiring tokens.

    Args:
        refresh_interval: Seconds between token refreshes. Default is `300`. Use `None` to disable caching
        cache_by_key: Function to generate cache keys for different auth contexts (e.g., OAuth scopes)
        retry_on: Status codes that trigger a cache invalidation and token refetch. Default is the protocol's
            unauthenticated status: `401` for HTTP, `UNAUTHENTICATED` (`16`) for gRPC.
            Use `[]` to disable.

    Example:
        ```python
        import schemathesis
        import requests

        @schemathesis.auth()
        class TokenAuth:
            def get(self, case, context):
                \"\"\"Fetch fresh authentication token\"\"\"
                response = requests.post(
                    "http://localhost:8000/auth/token",
                    json={"username": "demo", "password": "test"}
                )
                return response.json()["access_token"]

            def set(self, case, data, context):
                \"\"\"Apply token to test case headers\"\"\"
                case.headers = case.headers or {}
                case.headers["Authorization"] = f"Bearer {data}"
        ```

    """
    return GLOBAL_AUTH_STORAGE.auth(refresh_interval=refresh_interval, cache_by_key=cache_by_key, retry_on=retry_on)


auth.__dict__ = GLOBAL_AUTH_STORAGE.auth.__dict__
auth.set_from_requests = GLOBAL_AUTH_STORAGE.set_from_requests  # type: ignore[attr-defined]
