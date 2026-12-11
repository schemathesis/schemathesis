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
    UNDECLARED_REQUEST_BODY = "undeclared_request_body"

    @classmethod
    def from_str(cls, value: str) -> SchemathesisWarning:
        return {
            "missing_auth": cls.MISSING_AUTH,
            "missing_test_data": cls.MISSING_TEST_DATA,
            "base_url_mismatch": cls.BASE_URL_MISMATCH,
            "validation_mismatch": cls.VALIDATION_MISMATCH,
            "missing_deserializer": cls.MISSING_DESERIALIZER,
            "unused_openapi_auth": cls.UNUSED_OPENAPI_AUTH,
            "unsupported_regex": cls.UNSUPPORTED_REGEX,
            "method_not_allowed": cls.METHOD_NOT_ALLOWED,
            "constants_extraction": cls.CONSTANTS_EXTRACTION,
            "unmatched_filter": cls.UNMATCHED_FILTER,
            "unresolvable_reference": cls.UNRESOLVABLE_REFERENCE,
            "low_valid_rate": cls.LOW_VALID_RATE,
            "rate_limited": cls.RATE_LIMITED,
            "dictionary_mismatch": cls.DICTIONARY_MISMATCH,
            "timeout_units": cls.TIMEOUT_UNITS,
            "unsupported_field": cls.UNSUPPORTED_FIELD,
            "not_served": cls.NOT_SERVED,
            "undeclared_request_body": cls.UNDECLARED_REQUEST_BODY,
        }[value.lower()]
