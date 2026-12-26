from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from schemathesis.config._diff_base import DiffBase
from schemathesis.config._env import resolve, resolve_nested
from schemathesis.config._error import ConfigError
from schemathesis.core.validation import is_latin_1_encodable

if TYPE_CHECKING:
    from schemathesis.core.jsonschema.types import JsonValue

DEFAULT_RETRY_ON = (401,)


@dataclass(repr=False, slots=True)
class ApiKeyAuthConfig(DiffBase):
    api_key: str

    def __init__(self, *, api_key: str = "") -> None:
        self.api_key = resolve(api_key)


@dataclass(repr=False, slots=True)
class HttpBasicAuthConfig(DiffBase):
    username: str
    password: str

    def __init__(self, *, username: str = "", password: str = "") -> None:
        resolved_username = resolve(username)
        resolved_password = resolve(password)
        if resolved_username or resolved_password:
            _validate_basic(resolved_username, resolved_password)
        self.username = resolved_username
        self.password = resolved_password


@dataclass(repr=False, slots=True)
class HttpBearerAuthConfig(DiffBase):
    bearer: str

    def __init__(self, *, bearer: str = "") -> None:
        self.bearer = resolve(bearer)


@dataclass(repr=False, slots=True)
class DynamicTokenAuthConfig(DiffBase):
    """Dynamic token fetch authentication configuration."""

    path: str
    method: str
    payload: dict[str, JsonValue] | None
    payload_content_type: str
    extract_from: str
    extract_selector: str
    retry_on: list[int]

    def __init__(
        self,
        *,
        path: str = "",
        method: str = "post",
        payload: dict[str, JsonValue] | None = None,
        payload_content_type: str = "application/json",
        extract_from: str = "body",
        extract_selector: str = "",
        retry_on: list[int] | None = None,
    ) -> None:
        if path and not path.startswith("/"):
            raise ConfigError(f"Dynamic auth `path` must start with '/': {path!r}")
        if extract_from == "body" and extract_selector and not extract_selector.startswith("/"):
            raise ConfigError(
                f"Dynamic auth `extract_selector` must start with '/' when extract_from='body': {extract_selector!r}"
            )
        if not payload_content_type:
            raise ConfigError("Dynamic auth `payload_content_type` must be a non-empty media type string.")
        self.path = path
        self.method = method.lower()
        self.payload = {k: resolve(v) for k, v in payload.items()} if payload else None
        self.payload_content_type = payload_content_type
        self.extract_from = extract_from
        self.extract_selector = extract_selector
        self.retry_on = list(DEFAULT_RETRY_ON) if retry_on is None else retry_on


@dataclass(repr=False, slots=True)
class OpenAPIAuthConfig(DiffBase):
    schemes: dict[str, ApiKeyAuthConfig | HttpBasicAuthConfig | HttpBearerAuthConfig]

    def __init__(self, *, schemes: dict[str, dict[str, Any]] | None = None) -> None:
        if schemes is None:
            self.schemes = {}
        else:
            self.schemes = {}
            for name, scheme in schemes.items():
                # Detect config type by unique property sets
                if "api_key" in scheme:
                    self.schemes[name] = ApiKeyAuthConfig(**scheme)
                elif "username" in scheme and "password" in scheme:
                    self.schemes[name] = HttpBasicAuthConfig(**scheme)
                elif "bearer" in scheme:
                    self.schemes[name] = HttpBearerAuthConfig(**scheme)

    @property
    def is_defined(self) -> bool:
        return len(self.schemes) > 0


@dataclass(repr=False, slots=True)
class OpenAPIDynamicAuthConfig(DiffBase):
    schemes: dict[str, DynamicTokenAuthConfig]

    def __init__(self, *, schemes: dict[str, dict[str, Any]] | None = None) -> None:
        self.schemes = {name: DynamicTokenAuthConfig(**config) for name, config in (schemes or {}).items()}

    @property
    def is_defined(self) -> bool:
        return bool(self.schemes)


@dataclass(repr=False, slots=True)
class WFCAuthConfig(DiffBase):
    """Web Fuzzing Commons authentication configuration."""

    path: str
    user: str | None
    refresh_interval: int
    # Users that must not see each other's objects.
    peers: list[str] | None

    def __init__(
        self, *, path: str = "", user: str | None = None, refresh_interval: int = 300, peers: list[str] | None = None
    ) -> None:
        self.path = path
        self.user = user
        self.refresh_interval = refresh_interval
        self.peers = peers


@dataclass(repr=False, slots=True)
class WSSecurityAuthConfig(DiffBase):
    """Login that every SOAP message carries in its header."""

    username: str
    password: str
    password_type: Literal["text", "digest"]

    def __init__(
        self, *, username: str = "", password: str = "", password_type: Literal["text", "digest"] = "text"
    ) -> None:
        self.username = resolve(username)
        self.password = resolve(password)
        self.password_type = password_type


@dataclass(repr=False, slots=True)
class AuthConfig(DiffBase):
    basic: tuple[str, str] | None
    openapi: OpenAPIAuthConfig
    dynamic: OpenAPIDynamicAuthConfig
    wfc: WFCAuthConfig | None
    ws_security: WSSecurityAuthConfig | None
    auto_signup: bool

    def __init__(
        self,
        *,
        basic: dict[str, str] | None = None,
        openapi: dict[str, dict[str, Any]] | None = None,
        dynamic: dict[str, Any] | None = None,
        wfc: dict[str, Any] | None = None,
        ws_security: dict[str, Any] | None = None,
        auto_signup: bool = True,
    ) -> None:
        self.auto_signup = auto_signup
        # Part of the message, so it goes next to any credentials of the HTTP request.
        self.ws_security = WSSecurityAuthConfig(**ws_security) if ws_security is not None else None
        if basic is not None:
            assert "username" in basic
            username = resolve(basic["username"])
            assert "password" in basic
            password = resolve(basic["password"])
            _validate_basic(username, password)
            self.basic = (username, password)
        else:
            self.basic = None

        self.openapi = OpenAPIAuthConfig(schemes=openapi)

        self.dynamic = OpenAPIDynamicAuthConfig(schemes=dynamic.get("openapi") if dynamic else None)
        overlap = set(self.openapi.schemes) & set(self.dynamic.schemes)
        if overlap:
            if len(overlap) == 1:
                (name,) = overlap
                raise ConfigError(
                    f"Scheme {name!r} appears in both auth.openapi and auth.dynamic.openapi. Use one or the other."
                )
            names = ", ".join(f"'{n}'" for n in sorted(overlap))
            raise ConfigError(
                f"Schemes {names} appear in both auth.openapi and auth.dynamic.openapi. Use one or the other."
            )

        if wfc is not None:
            self.wfc = WFCAuthConfig(**resolve_nested(wfc))._mark_source_keys(wfc)
        else:
            self.wfc = None

        # Validate mutual exclusivity
        openapi_aware = self.openapi.is_defined or self.dynamic.is_defined
        auth_methods = sum(
            [
                self.basic is not None,
                openapi_aware,
                self.wfc is not None,
            ]
        )
        if auth_methods > 1:
            methods = []
            if self.basic is not None:
                methods.append("[auth.basic] (generic basic authentication)")
            if openapi_aware:
                methods.append("[auth.openapi.*] or [auth.dynamic.openapi.*] (OpenAPI-aware authentication)")
            if self.wfc is not None:
                methods.append("[auth.wfc] (Web Fuzzing Commons authentication)")

            raise ConfigError(
                "Cannot use multiple authentication methods simultaneously.\n\n"
                "You have configured:\n" + "\n".join(f"  - {m}" for m in methods) + "\n\n"
                "Please choose one authentication method."
            )

    def update(
        self,
        *,
        basic: tuple[str, str] | None = None,
        wfc_path: str | None = None,
        wfc_user: str | None = None,
    ) -> None:
        """Apply explicit CLI or user-code overrides; they win over the config file and skip the exclusivity check."""
        if basic is not None:
            _validate_basic(*basic)
            self.basic = basic
            self._mark_source_keys(("basic",))

        if wfc_path is not None:
            # Only the options named on the command line override the configured ones.
            self.wfc = WFCAuthConfig(path=resolve(wfc_path), user=resolve(wfc_user))
            self.wfc._mark_source_keys(("path", "user") if wfc_user is not None else ("path",))
            self._mark_source_keys(("wfc",))
        elif wfc_user is not None:
            self.wfc = WFCAuthConfig(user=resolve(wfc_user))._mark_source_keys(("user",))
            self._mark_source_keys(("wfc",))

    @classmethod
    def from_hierarchy(cls, configs: list[AuthConfig]) -> AuthConfig:  # type: ignore[override]  # reads `wfc`
        # Bare `super()` breaks under `@dataclass(slots=True)` on Python < 3.13.
        output: AuthConfig = DiffBase.from_hierarchy.__func__(cls, configs)  # type: ignore[attr-defined]
        # `wfc` is unset by default, so the generic merge would take the whole section from one level.
        wfc_configs = [config.wfc for config in configs if config.wfc is not None]
        if len(wfc_configs) > 1:
            output.wfc = WFCAuthConfig.from_hierarchy(wfc_configs)
        return output

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthConfig:
        return cls(
            basic=data.get("basic"),
            openapi=data.get("openapi"),
            dynamic=data.get("dynamic"),
            wfc=data.get("wfc"),
            ws_security=data.get("ws_security"),
            auto_signup=data.get("auto-signup", True),
        )._mark_source_keys(data)

    @property
    def all_openapi_schemes(
        self,
    ) -> dict[str, ApiKeyAuthConfig | HttpBasicAuthConfig | HttpBearerAuthConfig | DynamicTokenAuthConfig]:
        """Combined static and dynamic OpenAPI security schemes."""
        return {**self.openapi.schemes, **self.dynamic.schemes}

    @property
    def is_defined(self) -> bool:
        return self.basic is not None or self.openapi.is_defined or self.dynamic.is_defined or self.wfc is not None


def _validate_basic(username: str, password: str) -> None:
    if not is_latin_1_encodable(username):
        raise ConfigError("Username should be latin-1 encodable.")
    if not is_latin_1_encodable(password):
        raise ConfigError("Password should be latin-1 encodable.")
