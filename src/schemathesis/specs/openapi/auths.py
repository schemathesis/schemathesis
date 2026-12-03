from __future__ import annotations

import json
import textwrap
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import requests

from schemathesis.auths import InProcessAuthRequestError, send_auth_request
from schemathesis.core.errors import AuthenticationError, MalformedMediaType
from schemathesis.core.failures import reason_phrase
from schemathesis.core.media_types import is_form_urlencoded, is_json
from schemathesis.core.output import prepare_response_payload
from schemathesis.core.transforms import UNRESOLVABLE, resolve_pointer
from schemathesis.core.transport import AUTH_REJECTION_STATUSES
from schemathesis.schemas import get_full_path

if TYPE_CHECKING:
    from schemathesis.auths import AuthContext, AuthEndpointResponse
    from schemathesis.config import OutputConfig
    from schemathesis.core.jsonschema.types import JsonValue
    from schemathesis.generation.case import Case


def _response_block(status_code: int, text: str, config: OutputConfig) -> str:
    reason = reason_phrase(status_code)
    payload = prepare_response_payload(text, config=config)
    return f"\n[{status_code}] {reason}:\n" + textwrap.indent(f"\n`{payload}`", "    ")


@dataclass(slots=True)
class ApiKeyAuthProvider:
    """Puts the API key into the header, query parameter or cookie its security scheme names."""

    value: str
    """The API key value to use."""
    name: str
    """The parameter name."""
    location: str
    """Where to place the key: 'header', 'query', or 'cookie'."""

    def get(self, _: Case, __: AuthContext) -> str:
        return self.value

    def set(self, case: Case, data: str, __: AuthContext) -> None:
        if self.location == "header":
            case.headers[self.name] = data
        elif self.location == "query":
            case.query[self.name] = data
        elif self.location == "cookie":
            case.cookies[self.name] = data


@dataclass(slots=True)
class HttpBasicAuthProvider:
    username: str
    """The username for basic auth."""
    password: str
    """The password for basic auth."""

    def get(self, _: Case, __: AuthContext) -> tuple[str, str]:
        return self.username, self.password

    def set(self, case: Case, data: tuple[str, str], __: AuthContext) -> None:
        from requests.auth import _basic_auth_str

        case.headers["Authorization"] = _basic_auth_str(*data)


@dataclass(slots=True)
class HttpBearerAuthProvider:
    bearer: str
    """The bearer token value."""

    def get(self, _: Case, __: AuthContext) -> str:
        return self.bearer

    def set(self, case: Case, data: str, __: AuthContext) -> None:
        case.headers["Authorization"] = f"Bearer {data}"


@dataclass(slots=True)
class SignUpRequest:
    """Request that creates the account a login uses."""

    path: str
    payload: dict[str, JsonValue]
    payload_content_type: str


@dataclass(slots=True)
class DynamicTokenAuthProvider:
    """Auth provider that fetches a token from an endpoint at test time."""

    path: str
    method: str
    payload: dict[str, JsonValue] | None
    extract_from: str
    extract_selector: str
    _applier: HttpBearerAuthProvider | ApiKeyAuthProvider
    payload_content_type: str = "application/json"
    # Sent once when the login fails with a client error, to recreate an account a test deleted.
    sign_up: SignUpRequest | None = None

    def get(self, case: Case, ctx: AuthContext) -> str:
        response = self._send(ctx, self.method, self.path, self.payload, self.payload_content_type)
        # A rate-limited login says nothing about the account.
        if self.sign_up is not None and 400 <= response.status_code < 500 and response.status_code != 429:
            sign_up = self.sign_up
            self._send(ctx, "post", sign_up.path, sign_up.payload, sign_up.payload_content_type)
            response = self._send(ctx, self.method, self.path, self.payload, self.payload_content_type)
        return self._extract_token(response, ctx.operation.schema.config.output)

    def _send(
        self, ctx: AuthContext, method: str, path: str, payload: dict[str, JsonValue] | None, payload_content_type: str
    ) -> AuthEndpointResponse:
        schema = ctx.operation.schema
        body, headers = self._build_body(payload, payload_content_type)
        try:
            return send_auth_request(
                ctx.app,
                method=method.upper(),
                url=get_full_path(schema.get_base_url() + "/", path),
                path=path,
                body=body,
                headers=headers,
                settings=schema.config.request_settings_for(operation=ctx.operation),
                allow_redirects=True,
            )
        except InProcessAuthRequestError as exc:
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                f"{exc.interface} auth request failed: {exc.cause}",
            ) from exc.cause
        # `requests` raises TLS setup failures, such as a missing client certificate file, as raw `OSError`.
        except (requests.exceptions.RequestException, OSError) as exc:
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                f"Connection to auth endpoint failed: {exc}",
            ) from exc

    def _build_body(
        self, payload: dict[str, JsonValue] | None, payload_content_type: str
    ) -> tuple[bytes | None, dict[str, str]]:
        if payload is None:
            return None, {}
        try:
            form = is_form_urlencoded(payload_content_type)
            json_like = is_json(payload_content_type)
        except MalformedMediaType as exc:
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                f"Malformed payload_content_type {payload_content_type!r}: {exc}",
            ) from exc
        if form:
            body = urlencode(payload).encode("utf-8")
        elif json_like:
            body = json.dumps(payload).encode("utf-8")
        else:
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                f"Unsupported payload_content_type {payload_content_type!r}. "
                "Supported: 'application/json' (and any '+json' variant) "
                "and 'application/x-www-form-urlencoded'.",
            )
        return body, {"Content-Type": payload_content_type}

    def _extract_token(self, response: AuthEndpointResponse, output_config: OutputConfig) -> str:
        status_code = response.status_code
        text = response.text
        if status_code in AUTH_REJECTION_STATUSES:
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                "Auth endpoint rejected the credentials. Check the configured auth credentials.\n"
                + _response_block(status_code, text, output_config),
                include_common_causes=False,
            )
        if status_code >= 400:
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                "Auth endpoint returned an error response.\n" + _response_block(status_code, text, output_config),
            )
        if self.extract_from == "body":
            try:
                body = response.get_json()
            except ValueError as exc:
                raise AuthenticationError(
                    "DynamicTokenAuthProvider",
                    "get",
                    f"Auth endpoint returned non-JSON body: {text!r}",
                ) from exc
            raw = resolve_pointer(body, self.extract_selector)
            if raw is UNRESOLVABLE:
                raise AuthenticationError(
                    "DynamicTokenAuthProvider",
                    "get",
                    f"JSON Pointer {self.extract_selector!r} not found in auth response body: {body!r}",
                )
            if not isinstance(raw, str):
                raise AuthenticationError(
                    "DynamicTokenAuthProvider",
                    "get",
                    f"Expected a string at {self.extract_selector!r}, got {type(raw).__name__}: {raw!r}",
                )
            return raw
        if self.extract_from == "cookie":
            value = response.cookies.get(self.extract_selector)
            if value is None:
                raise AuthenticationError(
                    "DynamicTokenAuthProvider",
                    "get",
                    f"Cookie {self.extract_selector!r} not found in auth response. Present cookies: {list(response.cookies)!r}",
                )
            return value
        result = response.headers.get(self.extract_selector)
        if result is None:
            present = list(response.headers.keys())
            raise AuthenticationError(
                "DynamicTokenAuthProvider",
                "get",
                f"Header {self.extract_selector!r} not found in auth response. Present headers: {present!r}",
            )
        return result

    def set(self, case: Case, data: str, ctx: AuthContext) -> None:
        self._applier.set(case, data, ctx)
