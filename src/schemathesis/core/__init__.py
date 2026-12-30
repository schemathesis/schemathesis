from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from schemathesis.core.jsonschema.types import JsonValue

SCHEMATHESIS_TEST_CASE_HEADER = "X-Schemathesis-TestCaseId"
HYPOTHESIS_IN_MEMORY_DATABASE_IDENTIFIER = ":memory:"
INTERNAL_BUFFER_SIZE = 32 * 1024
# Generation gives up on a value that outgrows half the buffer, spending one unit per array item and
# two per character matched against a `pattern`. Past these sizes it never returns a value, unless the
# pattern repeats something that many times itself: most of such a value is copied, not drawn.
MAX_GENERATED_ITEMS = INTERNAL_BUFFER_SIZE // 2
MAX_GENERATED_PATTERN_MATCH_LENGTH = INTERNAL_BUFFER_SIZE // 4
# Longest array still drawn element by element; a pattern-matched element spends budget per
# character, so past this the draw stops being affordable.
MAX_DRAWN_ARRAY_ITEMS = 64
# Longest string worth building; specs write "no real limit" as `Integer.MAX_VALUE`.
MAX_STRING_LENGTH = 1024 * 1024
DEFAULT_MAX_SCENARIO_STEPS = 6
INJECTED_PATH_PARAMETER_KEY = "x-schemathesis-injected"


class NotSet: ...


NOT_SET = NotSet()


Body: TypeAlias = "JsonValue | bytes | NotSet"


class SpecificationFeature(enum.StrEnum):
    """Features that Schemathesis can provide for different specifications."""

    SCHEMA_ANALYSIS = "schema_analysis"
    STATEFUL_TESTING = "stateful_testing"
    COVERAGE = "coverage_tests"
    EXAMPLES = "example_tests"
    AUTH_BOOTSTRAP = "auth_bootstrap"
    # Telling served requests from refused ones by the response status code.
    STATUS_CODE_ANALYSIS = "status_code_analysis"
    # Telling requests refused for their data from requests for resources that do not exist.
    REJECTION_REASONS = "rejection_reasons"
    # Probing how the server handles HTTP edge cases (null bytes in headers, encoded path separators).
    HTTP_PROBES = "http_probes"
    # Filling dictionaries from API responses before testing starts.
    OPERATION_DICTIONARIES = "operation_dictionaries"
    # Recording HTTP/1.1 exchanges in HAR, VCR, WFC and pytest reports.
    HTTP_REPORTS = "http_reports"
    # Counting what hooks find in responses as behaviors of each operation.
    BEHAVIOR_SOURCES = "behavior_sources"
    # Describing REST endpoints in Web Fuzzing Commons reports.
    WFC_REPORTS = "wfc_reports"
    # Sending values that hooks suggest for request parameters while tests run.
    SUGGESTIONS = "suggestions"
    # Sending the configured WS-Security login in every message.
    WS_SECURITY = "ws_security"


@dataclass(slots=True)
class Specification:
    kind: SpecificationKind
    version: str

    @classmethod
    def openapi(cls, version: str) -> Specification:
        return cls(kind=SpecificationKind.OPENAPI, version=version)

    @classmethod
    def graphql(cls, version: str) -> Specification:
        return cls(kind=SpecificationKind.GRAPHQL, version=version)

    @classmethod
    def grpc(cls, version: str) -> Specification:
        return cls(kind=SpecificationKind.GRPC, version=version)

    @classmethod
    def soap(cls, version: str) -> Specification:
        return cls(kind=SpecificationKind.SOAP, version=version)

    @property
    def name(self) -> str:
        return f"{_DISPLAY_NAMES[self.kind]} {self.version}".strip()

    def supports_feature(self, feature: SpecificationFeature) -> bool:
        """Check if Schemathesis supports a given feature for this specification."""
        return feature in _FEATURES[self.kind]

    @property
    def optional_checks(self) -> frozenset[str]:
        """Checks that run only if the configuration names them."""
        return _OPTIONAL_CHECKS.get(self.kind, frozenset())


class SpecificationKind(enum.StrEnum):
    """Specification of the given schema."""

    OPENAPI = "openapi"
    GRAPHQL = "graphql"
    GRPC = "grpc"
    SOAP = "soap"


# Every kind needs an entry in both tables, so a new kind fails loudly instead of using another kind's values.
_DISPLAY_NAMES: dict[SpecificationKind, str] = {
    SpecificationKind.OPENAPI: "Open API",
    SpecificationKind.GRAPHQL: "GraphQL",
    SpecificationKind.GRPC: "gRPC",
    SpecificationKind.SOAP: "SOAP",
}
_FEATURES: dict[SpecificationKind, frozenset[SpecificationFeature]] = {
    SpecificationKind.OPENAPI: frozenset(
        {
            SpecificationFeature.REJECTION_REASONS,
            SpecificationFeature.SCHEMA_ANALYSIS,
            SpecificationFeature.STATEFUL_TESTING,
            SpecificationFeature.COVERAGE,
            SpecificationFeature.EXAMPLES,
            SpecificationFeature.AUTH_BOOTSTRAP,
            SpecificationFeature.STATUS_CODE_ANALYSIS,
            SpecificationFeature.HTTP_PROBES,
            SpecificationFeature.OPERATION_DICTIONARIES,
            SpecificationFeature.HTTP_REPORTS,
            SpecificationFeature.WFC_REPORTS,
            SpecificationFeature.SUGGESTIONS,
            SpecificationFeature.BEHAVIOR_SOURCES,
        }
    ),
    SpecificationKind.GRAPHQL: frozenset(
        {
            SpecificationFeature.REJECTION_REASONS,
            SpecificationFeature.STATEFUL_TESTING,
            SpecificationFeature.COVERAGE,
            SpecificationFeature.HTTP_PROBES,
            SpecificationFeature.OPERATION_DICTIONARIES,
            SpecificationFeature.HTTP_REPORTS,
            SpecificationFeature.SUGGESTIONS,
            SpecificationFeature.BEHAVIOR_SOURCES,
        }
    ),
    SpecificationKind.GRPC: frozenset(
        {
            SpecificationFeature.REJECTION_REASONS,
            SpecificationFeature.STATUS_CODE_ANALYSIS,
            SpecificationFeature.SCHEMA_ANALYSIS,
            SpecificationFeature.STATEFUL_TESTING,
            SpecificationFeature.COVERAGE,
        }
    ),
    SpecificationKind.SOAP: frozenset(
        {
            SpecificationFeature.WS_SECURITY,
            SpecificationFeature.SCHEMA_ANALYSIS,
            SpecificationFeature.STATEFUL_TESTING,
            SpecificationFeature.HTTP_REPORTS,
        }
    ),
}
# Most SOAP frameworks do not check requests against the WSDL unless a service turns it on, and some cannot read every
# XML form of a message. A WSDL usually does not say which operations are public.
_OPTIONAL_CHECKS: dict[SpecificationKind, frozenset[str]] = {
    SpecificationKind.SOAP: frozenset({"ignored_auth", "negative_data_rejection", "positive_data_acceptance"}),
}


def string_to_boolean(value: str) -> str | bool:
    if value.lower() in ("y", "yes", "t", "true", "on", "1"):
        return True
    if value.lower() in ("n", "no", "f", "false", "off", "0"):
        return False
    return value
