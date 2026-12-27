from __future__ import annotations

import enum


class SchemathesisWarning(enum.StrEnum):
    MISSING_AUTH = "missing_auth"
    MISSING_TEST_DATA = "missing_test_data"
    BASE_URL_MISMATCH = "base_url_mismatch"
    VALIDATION_MISMATCH = "validation_mismatch"
    MISSING_DESERIALIZER = "missing_deserializer"
    UNUSED_OPENAPI_AUTH = "unused_openapi_auth"
    UNSUPPORTED_REGEX = "unsupported_regex"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    CONSTANTS_EXTRACTION = "constants_extraction"
    UNMATCHED_FILTER = "unmatched_filter"
    UNRESOLVABLE_REFERENCE = "unresolvable_reference"
    LOW_VALID_RATE = "low_valid_rate"
    RATE_LIMITED = "rate_limited"
    DICTIONARY_MISMATCH = "dictionary_mismatch"
    TIMEOUT_UNITS = "timeout_units"
    UNSUPPORTED_FIELD = "unsupported_field"
    NOT_SERVED = "not_served"
    STATE_CONFLICT = "state_conflict"

    @classmethod
    def from_str(cls, value: str) -> SchemathesisWarning:
        return cls(value.lower())
