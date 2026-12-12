import pytest

from schemathesis.core.transforms import (
    UNRESOLVABLE,
    get_template_fields,
    jsonify_python_specific_types,
    resolve_path,
    resolve_pointer,
    resolve_pointer_all,
)

DOC = {
    "data": [
        {"id": 1, "tags": ["a", "b"]},
        {"id": 2, "tags": ["c"]},
        {"id": 3, "tags": []},
    ],
    "meta": {"page": 1},
    "literal-star": {"*": "stays-literal"},
    "empty": [],
    "scalar": 5,
    "with~slash/key": "yes",
}

PARTIAL_BRANCHES_DOC = {"data": [{"id": 1}, {"other": 2}, {"id": 3}]}
NO_BRANCHES_MATCH_DOC = {"data": [{"a": 1}, {"b": 2}]}


@pytest.mark.parametrize(
    ("doc", "pointer", "expected"),
    [
        (DOC, "/meta/page", [1]),
        (DOC, "/data/0/id", [1]),
        (DOC, "/data/*/id", [1, 2, 3]),
        (DOC, "/data/*/tags/*", ["a", "b", "c"]),
        (DOC, "/empty/*", []),
        (DOC, "/meta/*", []),
        (DOC, "/scalar/*", []),
        # `*` fans out only over lists; literal-`*` keys are reachable via resolve_pointer.
        (DOC, "/literal-star/*", []),
        (DOC, "", [DOC]),
        (DOC, "/with~0slash~1key", ["yes"]),
        (PARTIAL_BRANCHES_DOC, "/data/*/id", [1, 3]),
        (NO_BRANCHES_MATCH_DOC, "/data/*/id", []),
    ],
    ids=[
        "literal-dict-walk",
        "literal-list-index",
        "single-wildcard",
        "nested-wildcard",
        "wildcard-empty-list",
        "wildcard-over-dict",
        "wildcard-over-scalar",
        "wildcard-over-dict-with-literal-star-key",
        "empty-pointer",
        "escaped-tilde-slash",
        "partial-branch-drop",
        "all-branches-drop",
    ],
)
def test_resolve_pointer_all_returns_matches(doc, pointer, expected):
    assert resolve_pointer_all(doc, pointer) == expected


@pytest.mark.parametrize(
    ("doc", "pointer"),
    [
        (DOC, "/missing"),
        (DOC, "/data/missing"),
        (DOC, "/data/0/missing"),
        # UNRESOLVABLE only when the pointer fails BEFORE any wildcard.
        ({"meta": {"page": 1}}, "/missing/*/id"),
        (DOC, "data/0"),
        ({"data": "string"}, "/data/sub"),
    ],
    ids=[
        "missing-root-key",
        "literal-segment-over-list",
        "missing-key-after-index",
        "structural-error-before-wildcard",
        "missing-leading-slash",
        "literal-segment-over-scalar",
    ],
)
def test_resolve_pointer_all_unresolvable(doc, pointer):
    assert resolve_pointer_all(doc, pointer) is UNRESOLVABLE


# RFC 6901 section 4: `array-index = %x30 / ( %x31-39 *(%x30-39) )`
INVALID_ARRAY_INDICES = pytest.mark.parametrize(
    "token",
    ["-1", "01", "00", "+1", " 1", "1 ", "\u0661"],
    ids=["negative", "leading-zero", "double-zero", "plus-sign", "leading-space", "trailing-space", "non-ascii-digit"],
)
INDEX_DOC = {
    "items": [10, 20, 30],
    "many": list(range(12)),
    "rows": [[10, 20], [30, 40]],
    "keys": {token: f"key:{token}" for token in ["-1", "01", "00", "+1", " 1", "1 ", "\u0661"]},
}


@INVALID_ARRAY_INDICES
def test_resolve_pointer_rejects_invalid_array_index(token):
    assert resolve_pointer(INDEX_DOC, f"/items/{token}") is UNRESOLVABLE


@INVALID_ARRAY_INDICES
def test_resolve_pointer_all_rejects_invalid_array_index(token):
    assert resolve_pointer_all(INDEX_DOC, f"/items/{token}") is UNRESOLVABLE
    # Past a wildcard, the branch is dropped instead
    assert resolve_pointer_all(INDEX_DOC, f"/rows/*/{token}") == []


@INVALID_ARRAY_INDICES
def test_invalid_array_index_spellings_stay_object_keys(token):
    assert resolve_pointer(INDEX_DOC, f"/keys/{token}") == f"key:{token}"
    assert resolve_pointer_all(INDEX_DOC, f"/keys/{token}") == [f"key:{token}"]


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("/items/0", 10),
        ("/items/2", 30),
        ("/many/10", 10),
        ("/items/3", UNRESOLVABLE),
        ("/items/-", UNRESOLVABLE),
        ("/items/", UNRESOLVABLE),
        ("", INDEX_DOC),
    ],
    ids=["zero", "last", "multi-digit", "out-of-range", "past-the-end", "empty-token", "empty-pointer"],
)
def test_resolve_pointer_array_index(pointer, expected):
    expected_all = expected if expected is UNRESOLVABLE else [expected]
    assert resolve_pointer(INDEX_DOC, pointer) == expected
    assert resolve_pointer_all(INDEX_DOC, pointer) == expected_all


def test_resolve_path_integer_tokens():
    # Validator schema paths reach `resolve_path` with integer tokens
    assert resolve_path(INDEX_DOC, ["items", 0]) == 10
    assert resolve_path(INDEX_DOC, ["rows", 1, 0]) == 30
    assert resolve_path(INDEX_DOC, ["items", 3]) is UNRESOLVABLE


# More digits than `int()` converts by default (4300) raise `ValueError` instead of `IndexError`
OVERSIZED_INDEX = "1" * 5000


def test_resolve_pointer_oversized_array_index():
    assert resolve_pointer(INDEX_DOC, f"/items/{OVERSIZED_INDEX}") is UNRESOLVABLE
    assert resolve_pointer({"keys": {OVERSIZED_INDEX: 1}}, f"/keys/{OVERSIZED_INDEX}") == 1


def test_resolve_pointer_all_oversized_array_index():
    assert resolve_pointer_all(INDEX_DOC, f"/items/{OVERSIZED_INDEX}") is UNRESOLVABLE
    assert resolve_pointer_all(INDEX_DOC, f"/rows/*/{OVERSIZED_INDEX}") == []
    assert resolve_pointer_all({"keys": {OVERSIZED_INDEX: 1}}, f"/keys/{OVERSIZED_INDEX}") == [1]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"foo": True}, {"foo": "true"}),
        ({"foo": False}, {"foo": "false"}),
        ({"foo": None}, {"foo": "null"}),
        ([{"foo": None}], [{"foo": "null"}]),
        ([{"foo": {"bar": True}}], [{"foo": {"bar": "true"}}]),
        ({"foo": [True, None]}, {"foo": ["true", "null"]}),
        ({"foo": [[False]]}, {"foo": [["false"]]}),
        ({"foo": [{"bar": True}]}, {"foo": [{"bar": "true"}]}),
    ],
)
def test_jsonify_python_specific_types(value, expected):
    assert jsonify_python_specific_types(value) == expected


def test_jsonify_python_specific_types_leaves_input_alone():
    # The value may be a spec-declared example that later cases are built from.
    value = {"foo": True, "bar": [None]}
    assert jsonify_python_specific_types(value) == {"foo": "true", "bar": ["null"]}
    assert value == {"foo": True, "bar": [None]}


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("/users/{userId}/posts/{postId}", ("userId", "postId")),
        ("/p/{a}/{a}", ("a",)),
        ("/p/{.format}", (".format",)),
        ("/p/{c.d}", ("c.d",)),
        ("/p/{a:b}", ("a:b",)),
        ("/p/{a!b}", ("a!b",)),
        ("/p/{a[0]}", ("a[0]",)),
        ("/foo}/", ()),
        ("/p/{a}/{b", ()),
        ("/p/{}", ()),
    ],
    ids=[
        "plain",
        "repeated",
        "leading-dot",
        "dot",
        "colon",
        "exclamation",
        "brackets",
        "stray-close",
        "unclosed",
        "empty",
    ],
)
def test_get_template_fields(template, expected):
    assert get_template_fields(template) == expected
