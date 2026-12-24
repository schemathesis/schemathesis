from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeAlias

from schemathesis.config import ApiKeyAuthConfig, DynamicTokenAuthConfig, HttpBasicAuthConfig, HttpBearerAuthConfig
from schemathesis.config._error import ConfigError
from schemathesis.core.errors import InvalidSchema, SchemathesisError
from schemathesis.core.jsonschema.resolver import Resolver
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation.meta import negated_parameters
from schemathesis.specs.openapi._auth_retry import parse_cookie_header
from schemathesis.specs.openapi.adapter.references import maybe_resolve_with_resolver
from schemathesis.specs.openapi.adapter.validators import ensure_object
from schemathesis.specs.openapi.auths import (
    ApiKeyAuthProvider,
    DynamicTokenAuthProvider,
    HttpBasicAuthProvider,
    HttpBearerAuthProvider,
    SignUpRequest,
)

if TYPE_CHECKING:
    from schemathesis.auths import AuthContext, AuthProvider
    from schemathesis.generation.case import Case
    from schemathesis.schemas import APIOperation
    from schemathesis.specs.openapi.adapter.protocol import SecurityAdapter

ORIGINAL_SECURITY_TYPE_KEY = "x-original-security-type"

# OpenAPI `security` array: each entry maps scheme name to required scopes.
SecurityRequirements: TypeAlias = list[Mapping[str, list[str]]]

# Credential `in` value -> location; anything else is not a place a credential can go.
_IN_TO_CREDENTIAL_LOCATION = {
    "header": ParameterLocation.HEADER,
    "query": ParameterLocation.QUERY,
    "cookie": ParameterLocation.COOKIE,
}


@dataclass(slots=True, frozen=True)
class SecurityParameter:
    """A credential that an operation's security scheme sends, e.g. an API key header."""

    name: str
    location: ParameterLocation
    # Scheme `type` from the schema: `apiKey`, `http`, Swagger 2.0 `basic`, `oauth2` or `openIdConnect`.
    scheme_type: str
    # Parameter definition shaped like a declared one, for generating and serializing the credential.
    definition: dict[str, Any]


def _matches_security_parameter(
    definition: Mapping[str, Any],
    param_name: str,
    param_location: ParameterLocation,
) -> bool:
    """Whether the scheme `definition` sets this parameter."""
    ty = definition.get("type")

    # Swagger 2.0 writes HTTP Basic as its own `basic` type.
    if ty in ("http", "basic"):
        return param_name == "Authorization" and param_location == ParameterLocation.HEADER

    if ty == "apiKey":
        loc = definition.get("in")
        return (
            isinstance(loc, str)
            and param_name == definition.get("name")
            and param_location == _IN_TO_CREDENTIAL_LOCATION.get(loc)
        )

    return False


class OpenApiSecurity:
    raw_schema: Mapping[str, Any]
    adapter: SecurityAdapter
    resolver: Resolver
    _auth_provider_cache: dict[str, AuthProvider]
    _auth_provider_lock: threading.Lock
    _resolved_definitions: Mapping[str, Mapping[str, Any]] | None

    __slots__ = (
        "raw_schema",
        "adapter",
        "resolver",
        "_auth_provider_cache",
        "_auth_provider_lock",
        "_resolved_definitions",
    )

    def __init__(self, raw_schema: Mapping[str, Any], adapter: SecurityAdapter, resolver: Resolver) -> None:
        self.raw_schema = raw_schema
        self.adapter = adapter
        self.resolver = resolver
        self._auth_provider_cache = {}
        self._auth_provider_lock = threading.Lock()
        self._resolved_definitions = None

    @property
    def security_definitions(self) -> Mapping[str, Mapping[str, Any]]:
        if self._resolved_definitions is None:
            self._resolved_definitions = self.adapter.extract_security_definitions(self.raw_schema, self.resolver)
        return self._resolved_definitions

    def api_key_names(self) -> list[str]:
        """Header, query parameter and cookie names that the schema's API keys are sent under."""
        try:
            definitions = self.security_definitions
        except SchemathesisError:
            # Operations that use broken security schemes report them when they load
            return []
        return [
            definition["name"]
            for definition in definitions.values()
            # Swagger 2.0 definitions are not validated
            if isinstance(definition, Mapping)
            and definition.get("type") == "apiKey"
            and isinstance(definition.get("name"), str)
        ]

    def auth_provider_for(
        self,
        scheme: str,
        config: ApiKeyAuthConfig | HttpBasicAuthConfig | HttpBearerAuthConfig | DynamicTokenAuthConfig,
    ) -> AuthProvider:
        """Auth provider for `scheme`, built once and cached."""
        if scheme not in self._auth_provider_cache:
            # Each provider logs in on its own, so workers must share one.
            with self._auth_provider_lock:
                if scheme not in self._auth_provider_cache:
                    definition = self.security_definitions[scheme]
                    self._auth_provider_cache[scheme] = build_auth_provider(config, definition)
        return self._auth_provider_cache[scheme]

    def use_signed_up_account(
        self, scheme: str, config: DynamicTokenAuthConfig, sign_up: SignUpRequest, token: str
    ) -> None:
        """Log in to `scheme` through `config`, starting from the `token` the sign-up already obtained."""
        from schemathesis.auths import CacheEntry, CachingAuthProvider

        provider = build_auth_provider(config, self.security_definitions[scheme], sign_up=sign_up)
        assert isinstance(provider, CachingAuthProvider)
        provider.cache_entry = CacheEntry(data=token, expires=provider.timer() + provider.refresh_interval)
        self._auth_provider_cache[scheme] = provider

    def is_security_param_negated(self, case: Case) -> bool:
        """Whether the case negates one of the schema's security parameters."""
        return any(
            _matches_security_parameter(definition, name, location)
            for name, location in negated_parameters(case.meta)
            for definition in self.security_definitions.values()
        )

    def apply_auth(
        self,
        case: Case,
        context: AuthContext,
        configured_schemes: Mapping[
            str, ApiKeyAuthConfig | HttpBasicAuthConfig | HttpBearerAuthConfig | DynamicTokenAuthConfig
        ],
    ) -> bool:
        """Apply the first security requirement whose schemes are all configured; return whether one applied."""
        # Credentials would undo a security parameter that negative testing removed
        if self.is_security_param_negated(case):
            return False

        # Requirements are OR-ed (first match wins); schemes within one requirement are AND-ed
        security_requirements = effective_security_requirements(case.operation, self.raw_schema)

        if not security_requirements:
            return False

        security_definitions = self.security_definitions

        # Requirements with a deprecated scheme come last
        for requirement in sorted(
            security_requirements,
            key=lambda requirement: (
                isinstance(requirement, dict)
                and any(is_deprecated_scheme(security_definitions.get(scheme, {})) for scheme in requirement)
            ),
        ):
            if not isinstance(requirement, dict):
                continue
            providers_to_apply = []
            can_satisfy = True

            for key in requirement:
                scheme_name = self._configured_scheme_name(key, configured_schemes)
                if scheme_name is None:
                    can_satisfy = False
                    break

                config = configured_schemes[scheme_name]
                provider = self.auth_provider_for(scheme_name, config)
                providers_to_apply.append(provider)

            if can_satisfy and providers_to_apply:
                for provider in providers_to_apply:
                    data = provider.get(case, context)
                    assert data is not None
                    provider.set(case, data, context)
                case._has_explicit_auth = True
                return True

        return False

    def _configured_scheme_name(self, key: str, configured_schemes: Mapping[str, object]) -> str | None:
        """Name the credentials for requirement `key` are configured under: the key, or the component it references."""
        definitions = self.security_definitions
        definition = definitions.get(key)
        if definition is None:
            return None
        if key in configured_schemes:
            return key
        return next(
            (name for name, candidate in definitions.items() if candidate is definition and name in configured_schemes),
            None,
        )

    def unused_credentials(
        self,
        operation: APIOperation,
        headers: Mapping[str, Any],
        cookies: Mapping[str, Any],
        candidates: list[tuple[ParameterLocation, str]],
    ) -> list[tuple[ParameterLocation, str]]:
        """The `candidates` outside the first security requirement that `headers` and `cookies` fully provide."""
        sent = {_credential_key(ParameterLocation.HEADER, name) for name in headers}
        sent.update(_credential_key(ParameterLocation.COOKIE, name) for name in cookies)
        for name, value in headers.items():
            if name.lower() == "cookie" and isinstance(value, str):
                sent.update(
                    _credential_key(ParameterLocation.COOKIE, cookie) for cookie in parse_cookie_header(value) or ()
                )
        definitions = self.security_definitions
        for requirement in effective_security_requirements(operation, self.raw_schema):
            if not isinstance(requirement, dict):
                continue
            credentials = {_credential_of(definitions.get(scheme, {})) for scheme in requirement}
            if credentials <= sent:
                return [candidate for candidate in candidates if _credential_key(*candidate) not in credentials]
        return []


def is_deprecated_scheme(definition: object) -> bool:
    # Swagger 2.0 definitions are not validated
    return isinstance(definition, Mapping) and definition.get("deprecated") is True


def _credential_of(definition: Mapping[str, Any]) -> tuple[ParameterLocation, str] | None:
    """Where a security scheme sends its credential, as compared with sent ones."""
    scheme_type = definition.get("type")
    if scheme_type in ("http", "basic", "oauth2", "openIdConnect"):
        return _credential_key(ParameterLocation.HEADER, "Authorization")
    location = definition.get("in")
    name = definition.get("name")
    if (
        scheme_type == "apiKey"
        and isinstance(name, str)
        and isinstance(location, str)
        and location in _IN_TO_CREDENTIAL_LOCATION
    ):
        return _credential_key(_IN_TO_CREDENTIAL_LOCATION[location], name)
    return None


def _credential_key(location: ParameterLocation, name: str) -> tuple[ParameterLocation, str]:
    # Header names are case-insensitive, query and cookie names are not.
    return location, name.lower() if location == ParameterLocation.HEADER else name


@dataclass(slots=True)
class OpenApiSecurityParameters:
    _parameters: list[SecurityParameter]

    @classmethod
    def from_definition(
        cls,
        schema: Mapping[str, Any],
        operation: Mapping[str, Any],
        resolver: Resolver,
        adapter: SecurityAdapter,
    ) -> OpenApiSecurityParameters:
        return cls(list(adapter.extract_security_parameters(schema, operation, resolver)))

    def iter_parameters(self) -> Iterator[SecurityParameter]:
        return iter(self._parameters)


def extract_security_parameters_v2(
    schema: Mapping[str, Any], operation: Mapping[str, Any], resolver: Resolver
) -> Iterator[SecurityParameter]:
    defined = extract_security_definitions_v2(schema, resolver)
    unconditional = get_unconditional_security_schemes(schema, operation)

    for key in get_security_requirements(schema, operation):
        if key not in defined:
            continue
        definition = defined[key]
        ty = definition["type"]
        required = key in unconditional

        if ty == "apiKey":
            param = make_api_key_schema(definition, required=required, type="string")
        elif ty == "basic":
            parameter_schema = make_auth_header_schema(definition)
            param = make_auth_header(required=required, **parameter_schema)
        else:
            continue

        yield _security_parameter(param, ty)


def extract_security_parameters_v3(
    schema: Mapping[str, Any],
    operation: Mapping[str, Any],
    resolver: Resolver,
) -> Iterator[SecurityParameter]:
    return _iter_security_parameters_v3(schema, operation, extract_security_definitions_v3(schema, resolver))


def _iter_security_parameters_v3(
    schema: Mapping[str, Any], operation: Mapping[str, Any], defined: Mapping[str, Any]
) -> Iterator[SecurityParameter]:
    unconditional = get_unconditional_security_schemes(schema, operation)

    for key in get_security_requirements(schema, operation):
        if key not in defined:
            continue
        definition = defined[key]
        ty = definition["type"]
        required = key in unconditional

        if ty == "apiKey":
            param = make_api_key_schema(definition, required=required, schema={"type": "string"})
        elif ty == "http":
            parameter_schema = make_auth_header_schema(definition)
            param = make_auth_header(required=required, schema=parameter_schema)
        else:
            continue

        yield _security_parameter(param, ty)


def iter_bearer_token_parameters(operation: APIOperation) -> Iterator[SecurityParameter]:
    """`Authorization` headers containing the access tokens of the operation's OAuth 2 and OpenID Connect schemes."""
    raw_schema = operation.schema.raw_schema
    defined = operation.schema.security.security_definitions
    unconditional = get_unconditional_security_schemes(raw_schema, operation.definition.raw)
    for key in get_security_requirements(raw_schema, operation.definition.raw):
        ty = defined.get(key, {}).get("type")
        if ty in ("oauth2", "openIdConnect"):
            param = make_auth_header(
                required=key in unconditional, schema=make_auth_header_schema({"scheme": "bearer"})
            )
            yield _security_parameter(param, ty)


def _security_parameter(definition: dict[str, Any], scheme_type: str) -> SecurityParameter:
    definition[ORIGINAL_SECURITY_TYPE_KEY] = scheme_type
    location = definition["in"]
    return SecurityParameter(
        name=definition["name"],
        location=_IN_TO_CREDENTIAL_LOCATION.get(location, ParameterLocation.UNKNOWN)
        if isinstance(location, str)
        else ParameterLocation.UNKNOWN,
        scheme_type=scheme_type,
        definition=definition,
    )


def make_auth_header_schema(definition: dict[str, Any]) -> dict[str, str]:
    schema = definition.get("scheme", "basic")
    if not isinstance(schema, str):
        schema = "basic"
    schema = schema.lower()
    return {"type": "string", "format": f"_{schema}_auth"}


def make_auth_header(*, required: bool, **kwargs: Any) -> dict[str, Any]:
    return {"name": "Authorization", "in": "header", "required": required, **kwargs}


def make_api_key_schema(definition: dict[str, Any], *, required: bool, **kwargs: Any) -> dict[str, Any]:
    return {"name": definition["name"], "required": required, "in": definition["in"], **kwargs}


def _declared_security_requirements(schema: Mapping[str, Any], operation: Mapping[str, Any]) -> list[object]:
    requirements = operation.get("security", schema.get("security", []))
    if not isinstance(requirements, list):
        raise InvalidSchema("`security` must be a list of security requirement objects")
    return requirements


def _iter_security_requirements(
    schema: Mapping[str, Any], operation: Mapping[str, Any]
) -> Iterator[Mapping[str, list[str]]]:
    for requirement in _declared_security_requirements(schema, operation):
        if isinstance(requirement, dict):
            yield requirement


def get_security_requirements(schema: Mapping[str, Any], operation: Mapping[str, Any]) -> list[str]:
    return [key for requirement in _iter_security_requirements(schema, operation) for key in requirement]


def get_unconditional_security_schemes(schema: Mapping[str, Any], operation: Mapping[str, Any]) -> set[str]:
    """Schemes every alternative requires. Alternatives are OR-ed, so the rest are individually optional."""
    requirements = [set(requirement) for requirement in _iter_security_requirements(schema, operation)]
    if not requirements:
        return set()
    return set.intersection(*requirements)


def has_optional_auth(schema: Mapping[str, Any], operation: Mapping[str, Any]) -> bool:
    return {} in _declared_security_requirements(schema, operation)


def effective_security_requirements(operation: APIOperation, raw_schema: Mapping[str, Any]) -> SecurityRequirements:
    """The operation's security requirements; an auth-inference overlay replaces the declared ones."""
    overlay = operation.schema._inferred_security.get(operation.label)
    if overlay is not None:
        return list(overlay)
    return operation.definition.raw.get("security", raw_schema.get("security", []))


def get_effective_security_scheme_names(operation: APIOperation, raw_schema: Mapping[str, Any]) -> list[str]:
    return [
        key
        for requirement in effective_security_requirements(operation, raw_schema)
        if isinstance(requirement, dict)
        for key in requirement
    ]


def declares_security(operation: APIOperation) -> bool:
    """Whether the operation requires credentials: its own, schema-level or inferred security."""
    return bool(get_effective_security_scheme_names(operation, operation.schema.raw_schema))


def has_effective_optional_auth(operation: APIOperation, raw_schema: Mapping[str, Any]) -> bool:
    return {} in effective_security_requirements(operation, raw_schema)


def extract_security_definitions_v2(schema: Mapping[str, Any], resolver: Resolver) -> Mapping[str, Any]:
    definitions = schema.get("securityDefinitions", {})
    # Swagger 2.0 schemas are not validated; a `securityDefinitions` or definition that is not an object defines nothing
    if not isinstance(definitions, Mapping):
        return {}
    return {key: definition for key, definition in definitions.items() if isinstance(definition, Mapping)}


def extract_security_definitions_v3(schema: Mapping[str, Any], resolver: Resolver) -> Mapping[str, Any]:
    components = schema.get("components", {})
    ensure_object(components, "`components`")
    security_schemes = components.get("securitySchemes", {})
    ensure_object(security_schemes, "`components.securitySchemes`")
    resolver, security_schemes = maybe_resolve_with_resolver(security_schemes, resolver)
    definitions = {}
    for key, value in security_schemes.items():
        ensure_object(value, f"`components.securitySchemes.{key}`")
        definitions[key] = maybe_resolve_with_resolver(value, resolver)[1]
    return definitions


class SecuritySchemes(Mapping[str, Mapping[str, Any]]):
    """Component security schemes, plus schemes that a requirement names by URI reference."""

    __slots__ = ("_components", "_resolver", "_referenced")

    def __init__(self, components: Mapping[str, Mapping[str, Any]], resolver: Resolver) -> None:
        self._components = components
        self._resolver = resolver
        self._referenced: dict[str, Mapping[str, Any] | None] = {}

    def __getitem__(self, key: str) -> Mapping[str, Any]:
        # A component name takes precedence over a URI reference written the same way
        definition = self._components.get(key)
        if definition is not None:
            return definition
        if key not in self._referenced:
            self._referenced[key] = self._resolve(key)
        definition = self._referenced[key]
        if definition is None:
            raise KeyError(key)
        return definition

    def _resolve(self, reference: str) -> Mapping[str, Any] | None:
        try:
            definition = maybe_resolve_with_resolver({"$ref": reference}, self._resolver)[1]
        # A requirement key is arbitrary text: one that refers to no scheme is ignored, like an undefined name
        except (SchemathesisError, ValueError):
            return None
        return definition if isinstance(definition.get("type"), str) else None

    def __iter__(self) -> Iterator[str]:
        return iter(self._components)

    def __len__(self) -> int:
        return len(self._components)


def extract_security_definitions_v3_2(schema: Mapping[str, Any], resolver: Resolver) -> Mapping[str, Any]:
    return SecuritySchemes(extract_security_definitions_v3(schema, resolver), resolver)


def extract_security_parameters_v3_2(
    schema: Mapping[str, Any], operation: Mapping[str, Any], resolver: Resolver
) -> Iterator[SecurityParameter]:
    return _iter_security_parameters_v3(schema, operation, extract_security_definitions_v3_2(schema, resolver))


def build_auth_provider(
    config: ApiKeyAuthConfig | HttpBasicAuthConfig | HttpBearerAuthConfig | DynamicTokenAuthConfig,
    scheme: Mapping[str, Any],
    *,
    sign_up: SignUpRequest | None = None,
) -> AuthProvider:
    if isinstance(config, ApiKeyAuthConfig):
        return ApiKeyAuthProvider(value=config.api_key, name=scheme["name"], location=scheme["in"])

    elif isinstance(config, HttpBasicAuthConfig):
        return HttpBasicAuthProvider(username=config.username, password=config.password)

    elif isinstance(config, HttpBearerAuthConfig):
        return HttpBearerAuthProvider(bearer=config.bearer)

    elif isinstance(config, DynamicTokenAuthConfig):
        scheme_type = scheme.get("type")
        applier: HttpBearerAuthProvider | ApiKeyAuthProvider
        if scheme_type == "http":
            if scheme.get("scheme", "").lower() == "bearer":
                applier = HttpBearerAuthProvider(bearer="")
            else:
                raise ConfigError(
                    f"Dynamic token fetch is not supported for http/{scheme.get('scheme')} schemes. "
                    "Use bearer or apiKey schemes, or the programmatic AuthProvider API."
                )
        elif scheme_type == "apiKey":
            applier = ApiKeyAuthProvider(value="", name=scheme["name"], location=scheme["in"])
        elif scheme_type in ("oauth2", "openIdConnect"):
            applier = HttpBearerAuthProvider(bearer="")
        else:
            raise ConfigError(f"Dynamic token fetch is not supported for scheme type {scheme_type!r}.")
        # Local import: `schemathesis.auths` imports Open API internals
        from schemathesis.auths import CachingAuthProvider

        return CachingAuthProvider(
            DynamicTokenAuthProvider(
                path=config.path,
                method=config.method,
                payload=config.payload,
                payload_content_type=config.payload_content_type,
                extract_from=config.extract_from,
                extract_selector=config.extract_selector,
                _applier=applier,
                sign_up=sign_up,
            ),
            retry_on=list(config.retry_on),
        )

    # Config validation rejects any other type
    raise TypeError(f"Unknown auth config type: {type(config)}")  # pragma: no cover
