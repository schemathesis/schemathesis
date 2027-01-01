from __future__ import annotations

import codecs
import operator
import pathlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import reduce

import click
from click.core import ParameterSource

from schemathesis.cli.ext.options import CsvEnumChoice
from schemathesis.config import ReportFormat, SchemathesisConfig, SchemathesisWarning, get_workers_count
from schemathesis.core import errors, rate_limit, string_to_boolean, validation
from schemathesis.core.fs import file_exists
from schemathesis.core.transport import has_header
from schemathesis.core.validation import has_invalid_characters, is_latin_1_encodable
from schemathesis.filters import expression_to_filter_function
from schemathesis.generation import GenerationMode
from schemathesis.generation.metrics import MetricFunction

INVALID_DERANDOMIZE_MESSAGE = (
    "`--generation-deterministic` implies no database, so passing `--generation-database` too is invalid."
)
INVALID_SCHEMA_MESSAGE = "Invalid SCHEMA, must be a valid URL or file path."
FILE_DOES_NOT_EXIST_MESSAGE = "The specified file does not exist. Please provide a valid path to an existing file."
INVALID_BASE_URL_MESSAGE = (
    "The provided base URL is invalid. This URL serves as a prefix for all API endpoints you want to test. "
    "Make sure it is a properly formatted URL."
)
MISSING_REQUEST_CERT_MESSAGE = "The `--request-cert` option must be specified if `--request-cert-key` is used."
INVALID_ORIGIN_MESSAGE = (
    "The provided origin is invalid. It must contain only the scheme, host and port, as the path comes "
    "from the schema. Use `--url` if you want to set the path yourself."
)
CONFLICTING_URL_MESSAGE = "The `--url` and `--origin` options are mutually exclusive."
WFC_USER_REQUIRES_PATH_MESSAGE = "--auth-wfc-user requires --auth-wfc or path under [auth.wfc]"
MISSING_TLS_VERIFY_FILE_MESSAGE = "TLS verification CA bundle does not exist: `{}`"


def validate_baseline_flags(baseline: str | None, *, update: bool, prune: bool) -> None:
    if baseline is None and (update or prune):
        flag = "--baseline-update" if update else "--baseline-prune"
        raise click.UsageError(
            f"{flag} needs a baseline file - pass `--baseline PATH` or set `baseline` in your configuration file"
        )


def validate_url_overlap(base_url: str | None, origin: str | None) -> None:
    if base_url is not None and origin is not None:
        raise click.UsageError(CONFLICTING_URL_MESSAGE)


def validate_wfc_user(config: SchemathesisConfig, path: str | None, user: str | None) -> None:
    if user is None or path is not None:
        return
    projects = (config.projects.default, *config.projects.named.values())
    if not any(project.auth.wfc is not None and project.auth.wfc.path for project in projects):
        raise click.UsageError(WFC_USER_REQUIRES_PATH_MESSAGE)


def validate_request_cert_key(config: SchemathesisConfig, cert: str | None, key: str | None) -> None:
    if key is None or cert is not None:
        return
    projects = (config.projects.default, *config.projects.named.values())
    if not any(project.request_cert is not None for project in projects):
        raise click.UsageError(MISSING_REQUEST_CERT_MESSAGE)


def validate_tls_verify(value: bool | str | None) -> None:
    if isinstance(value, str) and not file_exists(value):
        raise click.UsageError(MISSING_TLS_VERIFY_FILE_MESSAGE.format(value))


def validate_schema_location(ctx: click.core.Context, param: click.core.Parameter, location: str) -> str:
    try:
        netloc = validation.parse_url(location).netloc
        if netloc:
            validate_url(location)
            return location
    except ValueError as exc:
        raise click.UsageError(INVALID_SCHEMA_MESSAGE) from exc
    if "\x00" in location or not location:
        raise click.UsageError(INVALID_SCHEMA_MESSAGE)
    exists = file_exists(location)
    # With an in-process app, anything that is not a file is a path the app serves its schema at
    config = ctx.find_object(SchemathesisConfig)
    if not exists and (ctx.params.get("app") is not None or (config is not None and config.app is not None)):
        return location
    if exists or bool(pathlib.Path(location).suffix):
        if not exists:
            raise click.UsageError(FILE_DOES_NOT_EXIST_MESSAGE)
        return location
    raise click.UsageError(INVALID_SCHEMA_MESSAGE)


def validate_url(value: str) -> None:
    from requests import PreparedRequest, RequestException

    try:
        PreparedRequest().prepare_url(value, {})
    except RequestException as exc:
        raise click.UsageError(INVALID_SCHEMA_MESSAGE) from exc


def validate_base_url(ctx: click.core.Context, param: click.core.Parameter, raw_value: str) -> str:
    try:
        validation.validate_base_url(raw_value)
    except ValueError:
        raise click.UsageError(INVALID_BASE_URL_MESSAGE) from None
    return raw_value


def validate_origin(ctx: click.core.Context, param: click.core.Parameter, raw_value: str | None) -> str | None:
    if raw_value is None:
        return None
    try:
        validation.validate_origin(raw_value)
    except ValueError:
        raise click.UsageError(INVALID_ORIGIN_MESSAGE) from None
    return raw_value


def validate_generation_codec(
    ctx: click.core.Context, param: click.core.Parameter, raw_value: str | None
) -> str | None:
    if raw_value is None:
        return raw_value
    try:
        codecs.getencoder(raw_value)
    except LookupError as exc:
        raise click.UsageError(f"Codec `{raw_value}` is unknown") from exc
    return raw_value


def validate_rate_limit(ctx: click.core.Context, param: click.core.Parameter, raw_value: str | None) -> str | None:
    if raw_value is None:
        return raw_value
    if raw_value == "auto":
        return raw_value
    try:
        rate_limit.parse_rate(raw_value)
        return raw_value
    except errors.IncorrectUsage as exc:
        raise click.UsageError(exc.args[0]) from exc


def validate_hypothesis_database(
    ctx: click.core.Context, param: click.core.Parameter, raw_value: str | None
) -> str | None:
    if raw_value is None:
        return raw_value
    if ctx.params.get("generation_deterministic"):
        raise click.UsageError(INVALID_DERANDOMIZE_MESSAGE)
    return raw_value


def validate_auth(
    ctx: click.core.Context, param: click.core.Parameter, raw_value: str | None
) -> tuple[str, str] | None:
    if raw_value is not None:
        with reraise_format_error(raw_value):
            user, password = raw_value.split(":", maxsplit=1)
        if not user:
            raise click.BadParameter("Username should not be empty.")
        if not is_latin_1_encodable(user):
            raise click.BadParameter("Username should be latin-1 encodable.")
        if not is_latin_1_encodable(password):
            raise click.BadParameter("Password should be latin-1 encodable.")
        return user, password
    return None


def validate_auth_overlap(auth: tuple[str, str] | None, headers: dict[str, str]) -> None:
    auth_is_set = auth is not None
    header_is_set = has_header(headers, "Authorization")
    if auth_is_set and header_is_set:
        raise click.BadParameter(
            "The `--auth` and `--header` options were both used to set the 'Authorization' header, "
            "which is not permitted."
        )


def validate_filter_expression(
    ctx: click.core.Context, param: click.core.Parameter, raw_value: str | None
) -> Callable | None:
    if raw_value:
        try:
            return expression_to_filter_function(raw_value)
        except ValueError:
            arg_name = param.opts[0]
            raise click.UsageError(f"Invalid expression for {arg_name}: {raw_value}") from None
    return None


def _validate_header(key: str, value: str, where: str) -> None:
    if not key:
        raise click.BadParameter(f"{where} name should not be empty.")
    if not is_latin_1_encodable(key):
        raise click.BadParameter(f"{where} name should be latin-1 encodable.")
    if not is_latin_1_encodable(value):
        raise click.BadParameter(f"{where} value should be latin-1 encodable.")
    if has_invalid_characters(key, value):
        raise click.BadParameter(f"Invalid return character or leading space in {where.lower()}.")


def validate_headers(
    ctx: click.core.Context, param: click.core.Parameter, raw_value: tuple[str, ...]
) -> dict[str, str]:
    headers = {}
    for header in raw_value:
        with reraise_format_error(header):
            key, value = header.split(":", maxsplit=1)
        value = value.lstrip()
        key = key.strip()
        _validate_header(key, value, where="Header")
        headers[key] = value
    return headers


def reduce_list(
    ctx: click.core.Context, param: click.core.Parameter, value: tuple[list[str]] | None
) -> list[str] | None:
    if not value:
        return None
    return reduce(operator.iadd, value, [])


def convert_maximize(
    ctx: click.core.Context, param: click.core.Parameter, value: tuple[list[str]]
) -> list[MetricFunction]:
    from schemathesis.generation.metrics import METRICS

    names: list[str] = reduce(operator.iadd, value, [])
    return METRICS.get_by_names(names)


def convert_generation_mode(
    ctx: click.core.Context, param: click.core.Parameter, value: str
) -> list[GenerationMode] | None:
    # Unless the flag is given, `[generation] mode` from the configuration file decides; both default to "all".
    if ctx.get_parameter_source(param.name) is ParameterSource.DEFAULT:
        return None
    return GenerationMode.from_choice(value)


def convert_boolean_string(
    ctx: click.core.Context, param: click.core.Parameter, value: str | None
) -> str | bool | None:
    if value is None:
        return value
    return string_to_boolean(value)


@contextmanager
def reraise_format_error(raw_value: str) -> Generator[None, None, None]:
    try:
        yield
    except ValueError as exc:
        raise click.BadParameter(f"Expected KEY:VALUE format, received {raw_value}.") from exc


def convert_workers(ctx: click.core.Context, param: click.core.Parameter, value: str | None) -> int | None:
    if value is None:
        return value
    if value == "auto":
        return get_workers_count()
    return int(value)


INVALID_REPORT_USAGE = (
    "Can't use `--report-preserve-bytes` without enabling cassette formats. "
    "Enable VCR or HAR format with `--report=vcr`, `--report-vcr-path`, "
    "`--report=har`, or `--report-har-path`"
)

WARNINGS_CHOICE = CsvEnumChoice(SchemathesisWarning)


def validate_preserve_bytes(ctx: click.core.Context, param: click.core.Parameter, raw_value: bool) -> bool:
    if not raw_value:
        return False

    report_formats = ctx.params.get("report_formats", []) or []
    vcr_enabled = ReportFormat.VCR in report_formats or ctx.params.get("report_vcr_path")
    har_enabled = ReportFormat.HAR in report_formats or ctx.params.get("report_har_path")

    if not (vcr_enabled or har_enabled):
        raise click.UsageError(INVALID_REPORT_USAGE)

    return True


def validate_warnings(
    ctx: click.core.Context, param: click.core.Parameter, value: str | None
) -> bool | None | list[SchemathesisWarning]:
    if value is None:
        return None
    boolean = string_to_boolean(value)
    if isinstance(boolean, bool):
        return boolean
    return WARNINGS_CHOICE.convert(value, param, ctx)  # type: ignore[return-value]
