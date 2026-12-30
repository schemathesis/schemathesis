import os
import re

import pytest

from schemathesis.config import ConfigError, GenerationConfig, SchemathesisConfig
from schemathesis.config._dictionaries import (
    OperationSource,
    ParameterDictionaryBinding,
    coerce_entries_for_type,
    pair_groups,
    parse_body_path,
)


def test_from_file_loaded_with_relative_path_and_escapes(tmp_path):
    (tmp_path / "edge.dict").write_text(
        '# header comment\n"admin"\n"root"\ncrlf="\\r\\n"\nnul="\\x00"\n', encoding="utf-8"
    )
    (tmp_path / "schemathesis.toml").write_text(
        """
[dictionaries.edge]
from-file = "edge.dict"
""",
        encoding="utf-8",
    )
    definition = SchemathesisConfig.from_path(tmp_path / "schemathesis.toml").dictionaries["edge"]
    assert [e.value for e in definition.entries] == ["admin", "root", "\r\n", "\x00"]
    assert definition.source_kind == "from-file"
    assert definition.source_path == str((tmp_path / "edge.dict").resolve())


def test_from_file_parse_error_reports_line_number(tmp_path):
    (tmp_path / "bad.dict").write_text('"ok"\nnot-quoted\n', encoding="utf-8")
    (tmp_path / "schemathesis.toml").write_text('[dictionaries.bad]\nfrom-file = "bad.dict"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="line 2: entry must be a quoted string"):
        SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")


def test_from_file_empty_is_error(tmp_path):
    (tmp_path / "empty.dict").write_text("# only comments\n", encoding="utf-8")
    (tmp_path / "schemathesis.toml").write_text('[dictionaries.empty]\nfrom-file = "empty.dict"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="contains no entries"):
        SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")


def test_file_dictionary_filters_non_finite_numbers(tmp_path):
    (tmp_path / "n.dict").write_text('"NaN"\n"Infinity"\n"3.14"\n', encoding="utf-8")
    (tmp_path / "schemathesis.toml").write_text('[dictionaries.n]\nfrom-file = "n.dict"\n', encoding="utf-8")
    config = SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")
    assert coerce_entries_for_type(config.dictionaries["n"].entries, "number") == ((2, 3.14),)


def test_operation_type_wide_dictionary_merges_per_key_with_project():
    config = SchemathesisConfig.from_dict(
        {
            "dictionaries": {
                "s": {"values": ["X"]},
                "i": {"values": [1]},
            },
            "generation": {"dictionaries": {"string": {"dictionary": "s", "probability": 0.1}}},
            "operations": [
                {
                    "include-tag": "search",
                    "generation": {"dictionaries": {"integer": {"dictionary": "i", "probability": 0.3}}},
                }
            ],
        }
    )
    merged = GenerationConfig.from_hierarchy(
        [
            config.projects.default.operations.operations[0].generation,
            config.projects.default.generation,
        ]
    )
    assert set(merged.dictionaries) == {"string", "integer"}


def test_provenance_index_uses_original_position_after_type_filter():
    config = SchemathesisConfig.from_dict({"dictionaries": {"mixed": {"values": ["bad", "1", "42"]}}})
    assert coerce_entries_for_type(config.dictionaries["mixed"].entries, "integer") == ((1, 1), (2, 42))


@pytest.mark.parametrize("value", [float("nan"), float("inf")], ids=["nan", "inf"])
def test_inline_non_finite_value_rejected_by_schema(value):
    with pytest.raises(ConfigError, match="Must be one of: string or integer or number"):
        SchemathesisConfig.from_dict({"dictionaries": {"x": {"values": [value]}}})


def test_absolute_dictionary_file_path(tmp_path):
    dict_file = tmp_path / "abs.dict"
    dict_file.write_text('"ok"\n', encoding="utf-8")
    # TOML literal (single-quoted) string skips escape processing so the Windows
    # path's backslashes don't get parsed as `\U` / `\a` sequences.
    (tmp_path / "schemathesis.toml").write_text(f"[dictionaries.x]\nfrom-file = '{dict_file}'\n", encoding="utf-8")
    config = SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")
    assert config.dictionaries["x"].source_path == str(dict_file)


def test_dictionary_file_path_substitutes_environment_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("DICTIONARY_FILE", "words.dict")
    (tmp_path / "words.dict").write_text('"ok"\n', encoding="utf-8")
    (tmp_path / "schemathesis.toml").write_text(
        '[dictionaries.x]\nfrom-file = "${DICTIONARY_FILE}"\n', encoding="utf-8"
    )
    config = SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")
    assert [entry.value for entry in config.dictionaries["x"].entries] == ["ok"]


def test_missing_dictionary_file_reports_error(tmp_path):
    (tmp_path / "schemathesis.toml").write_text('[dictionaries.x]\nfrom-file = "missing.dict"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="Dictionary file `missing.dict` not found"):
        SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")


def test_unreadable_dictionary_file_reports_error(tmp_path):
    denied = tmp_path / "denied.dict"
    denied.write_text('"ok"\n', encoding="utf-8")
    denied.chmod(0)
    try:
        if os.access(denied, os.R_OK):
            pytest.skip("filesystem ignored chmod 0 (likely running as root)")
        (tmp_path / "schemathesis.toml").write_text('[dictionaries.x]\nfrom-file = "denied.dict"\n', encoding="utf-8")
        with pytest.raises(ConfigError, match="is not readable"):
            SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")
    finally:
        denied.chmod(0o644)


@pytest.mark.parametrize(
    "content,match",
    [
        ('"a\\"', "trailing backslash"),
        ('"a\\x"', r"truncated \\x escape"),
        ('"\\xZZ"', r"invalid hex escape `\\xZZ`"),
        ('"\\q"', r"unknown escape `\\q`"),
        ('="value"', "invalid entry name ``"),
        ('foo+bar="x"', "invalid entry name `foo\\+bar`"),
    ],
    ids=["trailing-backslash", "truncated-hex", "invalid-hex", "unknown-escape", "empty-prefix", "non-alphanumeric"],
)
def test_libfuzzer_parse_errors(tmp_path, content, match):
    (tmp_path / "bad.dict").write_text(content + "\n", encoding="utf-8")
    (tmp_path / "schemathesis.toml").write_text('[dictionaries.x]\nfrom-file = "bad.dict"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        SchemathesisConfig.from_path(tmp_path / "schemathesis.toml")


@pytest.mark.parametrize(
    "values,ty,expected",
    [
        ([42, 3.14], "string", ((0, "42"), (1, "3.14"))),
        ([42, "10"], "number", ((0, 42), (1, 10.0))),
        ([3.14, 42], "integer", ((1, 42),)),
        (["", "  ", "5"], "integer", ((2, 5),)),
        (["", "  ", "1.5"], "number", ((2, 1.5),)),
        (["abc"], "number", ()),
    ],
    ids=[
        "int-and-float-to-string",
        "int-and-numeric-string-to-number",
        "float-skipped-for-integer",
        "empty-and-whitespace-skipped-for-integer",
        "empty-and-whitespace-skipped-for-number",
        "non-numeric-string-skipped-for-number",
    ],
)
def test_coerce_entries_for_type_edges(values, ty, expected):
    config = SchemathesisConfig.from_dict({"dictionaries": {"x": {"values": values}}})
    assert coerce_entries_for_type(config.dictionaries["x"].entries, ty) == expected


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("body.x", "/x"),
        ("body.user.email", "/user/email"),
        ("body.items[*].name", "/items/*/name"),
        ("body.tags[*]", "/tags/*"),
        ("body.[*]", "/*"),
        ("body.deeply.nested.field", "/deeply/nested/field"),
        ("body.with-dash.under_score", "/with-dash/under_score"),
        ("body.$header.Session#2.@id", "/$header/Session#2/@id"),
        ("body.shape.@xsi:type", "/shape/@xsi:type"),
        ("body.first name[*].\u0928\u093e\u092e", "/first name/*/\u0928\u093e\u092e"),
        ("body.and/or.~user", "/and~1or/~0user"),
        ("body.@odata.type", "/@odata/type"),
        ("body.'@odata.type'", "/@odata.type"),
        ('body."@odata.type"', "/@odata.type"),
        ("body.items[*].tags.'a.b'", "/items/*/tags/a.b"),
        ("""body."it's[*].x".user's""", "/it's[*].x/user's"),
        ("body.'tags[]'.name", "/tags[]/name"),
        ("body.items[*].'a.b'[*].[*].x", "/items/*/a.b/*/*/x"),
        ("body.[*].'a][b'", "/*/a][b"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_parse_body_path_valid(expr, expected):
    assert parse_body_path(expr) == expected


@pytest.mark.parametrize(
    "expr,message",
    [
        ("body.", "Body binding key has empty path: `body.`"),
        ("body..x", "Empty segment in path: `body..x`"),
        ("body.x..y", "Empty segment in path: `body.x..y`"),
        ("body.x[3]", "Only `[*]` is supported in paths (got `[3]` in `body.x[3]`)"),
        ("body.x[a]", "Only `[*]` is supported in paths (got `[a]` in `body.x[a]`)"),
        ("body.x[*][*]", "Only `[*]` is supported in paths (got `[*][*]` in `body.x[*][*]`)"),
        ("body.x[**]", "Only `[*]` is supported in paths (got `[**]` in `body.x[**]`)"),
        ("body.x['a.b']", "Only `[*]` is supported in paths (got `['a` in `body.x['a.b']`)"),
        ("body.'a.b", "Invalid segment `'a` in path: `body.'a.b`"),
        ("body.'a'b", "Only `[*]` is supported in paths (got `b` in `body.'a'b`)"),
        ("body.''", "Invalid segment `''` in path: `body.''`"),
        ("body.'*'", "Invalid segment `'*'` in path: `body.'*'`"),
        ("body.*", "Invalid segment `*` in path: `body.*`"),
        ("body.x*", "Invalid segment `x*` in path: `body.x*`"),
        ("body.x][*]", "Invalid segment `x]` in path: `body.x][*]`"),
        ("body.[a]", "Invalid segment `` in path: `body.[a]`"),
        ("body.x.", "Empty segment in path: `body.x.`"),
    ],
    ids=lambda v: v if v.startswith("body") else "",
)
def test_invalid_body_binding_key_rejected(expr, message):
    with pytest.raises(ConfigError) as exc:
        SchemathesisConfig.from_dict(
            {"dictionaries": {"d": {"values": ["a"]}}, "parameters": {expr: {"dictionary": "d"}}}
        )
    assert str(exc.value) == message


@pytest.mark.parametrize("key", ["path.ids[*]", "query.ids[*].name", "query.ids[*][*]", "ids[*]"])
def test_parameter_items_binding_key_outside_query_header_or_cookie_rejected(key):
    with pytest.raises(ConfigError) as exc:
        SchemathesisConfig.from_dict(
            {"dictionaries": {"d": {"values": ["a"]}}, "parameters": {key: {"dictionary": "d"}}}
        )
    assert str(exc.value) == (
        f"Parameter `{key}` cannot target array items: use `query.<name>[*]`, `header.<name>[*]` or `cookie.<name>[*]`"
    )


@pytest.mark.parametrize(
    "values,ty",
    [
        (["", "  ", 3.14, "abc"], "integer"),
        (["", " ", "abc"], "number"),
    ],
    ids=["integer", "number"],
)
def test_type_wide_binding_without_eligible_entries_rejected(values, ty):
    with pytest.raises(ConfigError) as exc:
        SchemathesisConfig.from_dict(
            {
                "dictionaries": {"x": {"values": values}},
                "generation": {"dictionaries": {ty: {"dictionary": "x", "probability": 0.5}}},
            }
        )
    assert str(exc.value) == f"Dictionary `x` has no entries eligible for `{ty}` under `generation.dictionaries`"


@pytest.mark.parametrize(
    "values,ty",
    [
        ([7, ""], "integer"),
        ([42, "", "abc"], "number"),
    ],
    ids=["integer", "number"],
)
def test_type_wide_binding_accepts_dictionary_with_some_eligible_entries(values, ty):
    config = SchemathesisConfig.from_dict(
        {
            "dictionaries": {"x": {"values": values}},
            "generation": {"dictionaries": {ty: {"dictionary": "x", "probability": 0.5}}},
        }
    )
    assert repr(config.projects.default.generation.dictionaries) == (
        f"{{'{ty}': DictionaryBinding(dictionary='x', probability=0.5)}}"
    )


PARENTS = {"from-operation": "GET /api/parents", "pointer": "/data/*/id", "parameters": {"query.limit": 100}}


def test_from_operation_dictionary_is_parsed():
    definition = SchemathesisConfig.from_dict({"dictionaries": {"parents": PARENTS}}).dictionaries["parents"]
    assert (definition.entries, definition.source_kind, definition.source) == (
        (),
        "from-operation",
        OperationSource(operation="GET /api/parents", pointer="/data/*/id", parameters={"query.limit": 100}),
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {"from-operation": "GET /api/parents"},
            "`from-operation` needs `pointer` - a JSON Pointer to the values in the response body, e.g. `/data/*/id`.",
        ),
        (
            {"values": ["a"], "pointer": "/id"},
            "`pointer`, `parameters` and `query` apply only to `from-operation` dictionaries.",
        ),
        (
            {"values": ["a"], "query": "{ books { id } }"},
            "`pointer`, `parameters` and `query` apply only to `from-operation` dictionaries.",
        ),
        (
            {"values": ["a"], "from-operation": "GET /x", "pointer": "/id"},
            "`values`, `from-file` and `from-operation` are mutually exclusive - pick one.",
        ),
        (
            {"values": ["a"], "from-operation": "GET /x"},
            "`values`, `from-file` and `from-operation` are mutually exclusive - pick one.",
        ),
        (
            {"from-file": "words.dict", "from-operation": "GET /x"},
            "`values`, `from-file` and `from-operation` are mutually exclusive - pick one.",
        ),
        (
            {"from-operation": "GET /x", "pointer": "/id", "parameters": {"limit": 1}},
            "Dictionary `bad` parameter `limit` must start with `path.`, `query.`, `header.` or `cookie.`",
        ),
        (
            {"from-operation": "GET /x", "pointer": "/id", "parameters": {"body.id": 1}},
            "Dictionary `bad` parameter `body.id` must start with `path.`, `query.`, `header.` or `cookie.`",
        ),
        (
            {"from-operation": "Query.x", "pointer": "/id", "query": "{ x }", "parameters": {"$limit": 1}},
            "Dictionary `bad` parameter `$limit` must be a GraphQL variable name, e.g. `limit` for `$limit`",
        ),
    ],
    ids=[
        "no-pointer",
        "pointer-without-source",
        "query-without-source",
        "two-sources",
        "values-and-operation-without-pointer",
        "file-and-operation-without-pointer",
        "no-location",
        "body-location",
        "not-a-variable",
    ],
)
def test_invalid_from_operation_dictionary(payload, message):
    with pytest.raises(ConfigError, match=re.escape(message)):
        SchemathesisConfig.from_dict({"dictionaries": {"bad": payload}})


def test_graphql_source_parameters_are_query_variables():
    query = "query($parentId: ID!) { children(parentId: $parentId) { id } }"
    payload = {
        "from-operation": "Query.children",
        "query": query,
        "pointer": "/data/children/*/id",
        "parameters": {"parentId": {"dictionary": "parents"}},
    }
    config = SchemathesisConfig.from_dict({"dictionaries": {"parents": PARENTS, "children": payload}})
    assert config.dictionaries["children"].source == OperationSource(
        operation="Query.children",
        pointer="/data/children/*/id",
        parameters={"parentId": ParameterDictionaryBinding(dictionary="parents", probability=1.0)},
        query=query,
    )


# The dictionary has no entries until setup fetches them.
def test_type_wide_binding_accepts_from_operation_dictionary():
    config = SchemathesisConfig.from_dict(
        {
            "dictionaries": {"parents": PARENTS},
            "generation": {"dictionaries": {"string": {"dictionary": "parents", "probability": 0.1}}},
        }
    )
    assert repr(config.projects.default.generation.dictionaries) == (
        "{'string': DictionaryBinding(dictionary='parents', probability=0.1)}"
    )


CHILDREN = {
    "from-operation": "GET /api/parents/{parentId}/children",
    "pointer": "/data/*/id",
    "parameters": {"path.parentId": {"dictionary": "parents"}},
}
TOYS = {
    "from-operation": "GET /api/parents/{parentId}/children/{childId}/toys",
    "pointer": "/data/*/id",
    "parameters": {"path.parentId": {"dictionary": "parents"}, "path.childId": {"dictionary": "children"}},
}


def _nested_dictionaries(**extra):
    return SchemathesisConfig.from_dict(
        {"dictionaries": {"parents": PARENTS, "children": CHILDREN, "toys": TOYS, **extra}}
    ).dictionaries


def test_source_parameters_set_dictionary_origin():
    assert {name: definition.origin for name, definition in _nested_dictionaries().items()} == {
        "parents": frozenset(),
        "children": frozenset({"parents"}),
        "toys": frozenset({"parents", "children"}),
    }


def test_pair_groups_lead_with_the_deepest_dictionary():
    dictionaries = _nested_dictionaries(colors={"values": ["red"]})
    groups = pair_groups([dictionaries[name] for name in ("parents", "colors", "toys", "children")])
    assert [(leader.name, [follower.name for follower in followers]) for leader, followers in groups] == [
        ("toys", ["parents", "children"]),
        ("colors", []),
    ]


def test_source_parameter_cycle_is_rejected():
    def bound_to(name):
        return {"from-operation": "GET /x/{id}", "pointer": "/id", "parameters": {"path.id": {"dictionary": name}}}

    with pytest.raises(ConfigError, match="Dictionary source parameters form a cycle: `[ab]` -> `[ab]` -> `[ab]`"):
        SchemathesisConfig.from_dict({"dictionaries": {"a": bound_to("b"), "b": bound_to("a")}})


def test_source_parameter_references_unknown_dictionary():
    children = {**CHILDREN, "parameters": {"path.parentId": {"dictionary": "nope"}}}
    with pytest.raises(
        ConfigError, match="Dictionary `children` parameter `path.parentId` references unknown dictionary `nope`"
    ):
        SchemathesisConfig.from_dict({"dictionaries": {"children": children}})
