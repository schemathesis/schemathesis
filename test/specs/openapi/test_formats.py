from base64 import b64decode

import jsonschema_rs
import pytest
from hypothesis import HealthCheck, Phase, given, seed, settings
from hypothesis import strategies as st

from schemathesis.config import GenerationConfig
from schemathesis.core.validation import check_header_name
from schemathesis.generation.hypothesis.examples import generate_many
from schemathesis.generation.modes import GenerationMode
from schemathesis.specs.openapi._hypothesis import _build_custom_formats, _canonical_strategy
from schemathesis.specs.openapi.coverage._schema import is_valid_header_value
from schemathesis.specs.openapi.formats import FORMAT_LENGTHS, register_string_format
from schemathesis.transport.serialization import Binary
from test.utils import find_first, run_given

FORMATS = _build_custom_formats(GenerationConfig(), GenerationMode.POSITIVE)
# Formats named by JSON Schema; the `_`-prefixed rest are internal and have their own invariants.
PUBLIC_FORMATS = sorted(name for name in FORMATS if not name.startswith("_"))
DRAFTS = {
    "draft4": jsonschema_rs.Draft4Validator,
    "draft7": jsonschema_rs.Draft7Validator,
    "2020-12": jsonschema_rs.Draft202012Validator,
}
SETTINGS = settings(max_examples=50, deadline=None, database=None, suppress_health_check=list(HealthCheck))


# The character set generation runs with by default; a codec-free one allows lone surrogates,
# which no JSON document can hold.
ALPHABET = st.characters(codec="utf-8")


def _resolve(name):
    strategy = FORMATS[name]
    if not isinstance(strategy, st.SearchStrategy):
        strategy = strategy(ALPHABET)
    return strategy


def _checked_formats():
    """Every (format, draft) pair where the draft checks the format rather than annotating it."""
    for name in PUBLIC_FORMATS:
        for label, validator_cls in DRAFTS.items():
            validator = validator_cls({"type": "string", "format": name}, validate_formats=True)
            if not validator.is_valid("!! not a valid anything !!"):
                yield pytest.param(name, validator, id=f"{name}-{label}")


@pytest.mark.parametrize(("name", "validator"), list(_checked_formats()))
def test_registered_format_satisfies_its_own_validator(name, validator):
    # A generator whose values its own validator rejects makes every use of that format a false positive.
    @run_given(_resolve(name), max_examples=50)
    def test(value):
        assert validator.is_valid(value), value


@pytest.mark.parametrize("name", PUBLIC_FORMATS)
def test_registered_format_generates_strings(name):
    @run_given(_resolve(name), max_examples=50)
    def test(value):
        assert isinstance(value, str), value


@pytest.mark.parametrize(("name", "bounds"), sorted(FORMAT_LENGTHS.items()))
def test_declared_format_lengths_hold(name, bounds):
    # A length window outside these is handled without drawing, so a generator reaching past them drops cases.
    low, high = bounds

    @run_given(_resolve(name), max_examples=50)
    def test(value):
        assert low <= len(value) <= high, value


@given(st.data())
@SETTINGS
def test_byte_format_is_base64(data):
    b64decode(data.draw(FORMATS["byte"]), validate=True)


@given(st.data())
@SETTINGS
def test_binary_format_holds_bytes(data):
    assert isinstance(data.draw(FORMATS["binary"]), Binary)


SIGNATURES = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"RIFF", b"%PDF-", b"PK\x03\x04")
FILE_SIGNATURES = pytest.mark.parametrize("signature", SIGNATURES, ids=["png", "jpeg", "gif", "webp", "pdf", "zip"])


@FILE_SIGNATURES
def test_binary_format_draws_real_files(signature):
    # Upload handlers that parse the file reject random bytes before reaching their own logic.
    find_first(FORMATS["binary"], lambda value: value.data.startswith(signature), max_examples=50)


@FILE_SIGNATURES
def test_length_bounded_binary_format_draws_real_files(signature):
    built = _canonical_strategy(
        {"type": "string", "format": "binary", "minLength": 1, "maxLength": 1000},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )
    find_first(built, lambda value: value.data.startswith(signature), max_examples=50)


def test_binary_format_still_draws_arbitrary_bytes():
    find_first(FORMATS["binary"], lambda value: value.data and not value.data.startswith(SIGNATURES), max_examples=50)


@pytest.mark.parametrize("name", ["_header_value", "_basic_auth", "_bearer_auth", "_if_match_header"])
def test_header_formats_are_transmittable(name):
    @run_given(FORMATS[name], max_examples=50)
    def test(value):
        assert is_valid_header_value(value), value


@given(FORMATS["_header_name"])
@SETTINGS
def test_header_name_format_is_a_token(value):
    check_header_name(value)


def test_registering_a_format_invalidates_built_strategies():
    # Strategies are cached across operations, and the cache key cannot see the format registry.
    schema = {"type": "string", "format": "test-digits"}
    assert _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator) is not None

    register_string_format("test-digits", st.text(alphabet="0123456789", min_size=1))
    built = _canonical_strategy(schema, GenerationConfig(), jsonschema_rs.Draft202012Validator)

    @run_given(built, max_examples=50)
    def test(value):
        assert value.isdigit(), value


@pytest.mark.parametrize(("name", "length"), [("uuid", 64), ("byte", 41), ("time-offset", 3)])
def test_length_that_no_format_value_has_allows_nothing(name, length):
    built = _canonical_strategy(
        {"type": "string", "format": name, "minLength": length, "maxLength": length},
        GenerationConfig(),
        jsonschema_rs.Draft4Validator,
    )

    assert built.is_empty


def test_narrow_length_window_on_many_format_properties():
    # Rejection sampling cannot clear twenty fields pinned to one length at once.
    properties = {
        f"f{index}": {"type": "string", "format": "date-time", "minLength": 25, "maxLength": 25} for index in range(20)
    }
    built = _canonical_strategy(
        {"type": "object", "properties": properties, "required": list(properties)},
        GenerationConfig(),
        jsonschema_rs.Draft4Validator,
    )
    validator = jsonschema_rs.Draft202012Validator({"type": "string", "format": "date-time"}, validate_formats=True)
    drawn = []

    @run_given(built, max_examples=50)
    def test(value):
        drawn.append(value)

    assert drawn
    for value in drawn:
        for name in properties:
            assert len(value[name]) == 25, value[name]
            assert validator.is_valid(value[name]), value[name]


# The shortest and longest value of each format, and a length in between that some values have.
LIMITED_FORMATS = [
    ("binary", 0, 30, 5000),
    ("byte", 0, 40, 5000),
    ("color", 3, 5, 7),
    ("date-time", 20, 26, 60),
    ("duration", 3, 15, 60),
    ("email", 5, 20, 255),
    ("full-time", 9, 15, 40),
    ("hostname", 3, 20, 253),
    ("idn-email", 5, 20, 255),
    ("idn-hostname", 3, 20, 253),
    ("ipv4", 7, 12, 15),
    ("ipv6", 2, 20, 45),
    ("iri", 11, 20, 5000),
    ("iri-reference", 11, 20, 5000),
    ("json-pointer", 0, 20, 5000),
    ("partial-time", 8, 12, 40),
    ("regex", 0, 20, 5000),
    ("relative-json-pointer", 1, 20, 5000),
    ("time", 9, 15, 40),
    ("time-offset", 1, 6, 6),
    ("time-secfrac", 2, 5, 40),
    ("uri", 11, 20, 5000),
    ("uri-reference", 11, 20, 5000),
    ("uri-template", 16, 30, 5000),
]


@pytest.mark.parametrize("kind", ["shortest", "maximum", "exact", "minimum", "longest"])
@pytest.mark.parametrize(
    ("name", "shortest", "between", "longest"), LIMITED_FORMATS, ids=[name for name, *_ in LIMITED_FORMATS]
)
def test_length_limits_on_many_format_properties_take_few_attempts(name, shortest, between, longest, kind):
    low, high = {
        "shortest": (0, shortest),
        "maximum": (0, between),
        "exact": (between, between),
        "minimum": (between, float("inf")),
        "longest": (longest, float("inf")),
    }[kind]
    limits = {"minLength": low} if high == float("inf") else {"minLength": low, "maxLength": high}
    schema = {"type": "string", "format": name, **limits}
    properties = {f"f{index}": schema for index in range(6)}
    built = _canonical_strategy(
        {"type": "object", "properties": properties, "required": list(properties)},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )
    validator = jsonschema_rs.Draft202012Validator({"type": "string", "format": name}, validate_formats=True)

    # The default limit on discarded examples applies.
    @seed(1)
    @settings(max_examples=5, database=None, deadline=None, phases=[Phase.generate])
    @given(built)
    def test(values):
        for key in properties:
            value = values[key]
            assert low <= len(value.data if isinstance(value, Binary) else value) <= high, value
            assert isinstance(value, Binary) or validator.is_valid(value), value

    test()


@pytest.mark.parametrize(
    ("name", "limits", "distinct_values", "distinct_lengths"),
    [
        ("uri", {"minLength": 30}, 90, 4),
        ("uri", {"maxLength": 30}, 90, 10),
        ("uri", {"maxLength": 12}, 40, 1),
        ("email", {"maxLength": 20}, 90, 10),
        ("hostname", {"minLength": 40}, 90, 5),
        ("duration", {"maxLength": 8}, 60, 5),
        ("json-pointer", {"minLength": 20}, 90, 5),
    ],
    ids=["long-uri", "uri", "short-uri", "email", "long-hostname", "short-duration", "json-pointer"],
)
def test_format_values_with_length_limits_stay_varied(name, limits, distinct_values, distinct_lengths):
    built = _canonical_strategy(
        {"type": "string", "format": name, **limits}, GenerationConfig(), jsonschema_rs.Draft202012Validator
    )
    values = set(generate_many(built, 100))

    # Repeated values waste requests.
    assert len(values) > distinct_values
    assert len({len(value) for value in values}) >= distinct_lengths


def test_regex_format_respects_generation_alphabet():
    built = _canonical_strategy(
        {"type": "string", "format": "regex"},
        GenerationConfig(allow_x00=False, codec="ascii"),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=50)
    def test(value):
        assert "\x00" not in value
        value.encode("ascii")


def test_canonical_strategy_cache_respects_header_exclusions():
    schema = {
        "type": "object",
        "properties": {"X-Foo": {"type": "string", "format": "_header_value", "minLength": 1, "maxLength": 1}},
        "required": ["X-Foo"],
        "additionalProperties": False,
    }

    def generation_config(allowed: str) -> GenerationConfig:
        excluded = "".join(chr(codepoint) for codepoint in range(128) if chr(codepoint) != allowed)
        return GenerationConfig(codec="ascii", exclude_header_characters=excluded)

    first_config = generation_config("A")
    second_config = generation_config("B")
    _canonical_strategy(schema, first_config, jsonschema_rs.Draft4Validator)
    built = _canonical_strategy(schema, second_config, jsonschema_rs.Draft4Validator)

    @run_given(built, max_examples=50)
    def test(value):
        assert value["X-Foo"] == "B"


@pytest.mark.parametrize(
    "keywords",
    [{"pattern": "^a+$"}, {"minLength": 2}, {"maxLength": 4}],
    ids=["pattern", "minLength", "maxLength"],
)
def test_binary_format_with_string_keywords(keywords):
    # Keywords written for JSON strings must not turn a binary payload into text.
    built = _canonical_strategy(
        {"type": "string", "format": "binary", **keywords},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=50)
    def test(value):
        assert isinstance(value, Binary), value


@pytest.mark.parametrize(
    ("items", "payload"),
    [
        ({"type": "string", "format": "binary"}, lambda item: item.data),
        (
            {
                "type": "object",
                "properties": {"file": {"type": "string", "format": "binary"}},
                "required": ["file"],
                "additionalProperties": False,
            },
            lambda item: item["file"].data,
        ),
    ],
    ids=["string", "object"],
)
def test_unique_binary_items_differ_by_bytes(items, payload):
    built = _canonical_strategy(
        {"type": "array", "items": items, "minItems": 2, "uniqueItems": True},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=10)
    def test(value):
        assert len({payload(item) for item in value}) == len(value) >= 2, value


@pytest.mark.parametrize("name", ["email", "idn-email", "hostname", "idn-hostname", "uri", "iri", "uri-template"])
def test_generated_domain_contains_a_dot(name):
    # A dotless domain is well-formed, yet the stricter checkers real services run reject it.
    @run_given(_resolve(name), max_examples=50)
    def test(value):
        assert "." in value.rsplit("@", 1)[-1], value


@pytest.mark.parametrize("name", ["email", "idn-email", "uri", "iri"])
def test_length_narrowed_domain_contains_a_dot(name):
    # A window under the plain generator's reach is handled by building for a length instead.
    built = _canonical_strategy(
        {"type": "string", "format": name, "maxLength": 20},
        GenerationConfig(),
        jsonschema_rs.Draft202012Validator,
    )

    @run_given(built, max_examples=50)
    def test(value):
        assert "." in value.rsplit("@", 1)[-1], value


@pytest.mark.parametrize(
    ("media_type", "keywords", "low", "high"),
    [
        ("application/octet-stream", {"minLength": 5, "maxLength": 5}, 5, 5),
        ("application/octet-stream", {"minLength": 1}, 1, float("inf")),
        ("application/octet-stream", {"maxLength": 3}, 0, 3),
        ("application/json", {"minLength": 2, "maxLength": 4}, 2, 4),
    ],
    ids=["exact", "min-only", "max-only", "json"],
)
def test_binary_format_respects_length_keywords(ctx, media_type, keywords, low, high):
    # An empty body for `minLength: 1` reads as a missing body to servers.
    operation = ctx.openapi.load_operation(
        "POST /upload",
        {
            "requestBody": ctx.openapi.request_body(
                {"type": "string", "format": "binary", **keywords}, media_type=media_type
            ),
        },
    )

    @run_given(operation.as_strategy(generation_mode=GenerationMode.POSITIVE), max_examples=10)
    def test(case):
        assert low <= len(case.body.data) <= high, case.body
