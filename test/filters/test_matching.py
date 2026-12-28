import re
from itertools import starmap

import pytest

import schemathesis
from schemathesis import filters
from schemathesis.core.errors import IncorrectUsage
from schemathesis.core.statistic import FilterCriterion, UnmatchedFilter
from schemathesis.schemas import APIOperation

RAW_SCHEMA = {
    "openapi": "3.0.2",
    "info": {"title": "Test", "description": "Test", "version": "0.1.0"},
    "paths": {
        "/users/": {
            "get": {
                "responses": {"200": {"description": "OK"}},
                "tags": ["Users"],
                "operationId": "getUsers",
            },
            "post": {"deprecated": True, "responses": {"200": {"description": "OK"}}, "tags": ["Users"]},
        },
        "/users/{user_id}/": {
            "patch": {
                "operationId": "patchUser",
                "responses": {"200": {"description": "OK"}},
            },
        },
        "/orders/": {
            "get": {"responses": {"200": {"description": "OK"}}, "tags": ["Orders", "SomeOther"]},
            "post": {"responses": {"200": {"description": "OK"}}, "tags": []},
        },
    },
}
SCHEMA = schemathesis.openapi.from_dict(RAW_SCHEMA)
USERS_GET = SCHEMA["/users/"]["GET"]
USERS_POST = SCHEMA["/users/"]["POST"]
USER_ID_PATCH = SCHEMA["/users/{user_id}/"]["PATCH"]
ORDERS_GET = SCHEMA["/orders/"]["GET"]
ORDERS_POST = SCHEMA["/orders/"]["POST"]
OPERATIONS = [USERS_GET, USERS_POST, USER_ID_PATCH, ORDERS_GET, ORDERS_POST]
NO_PATCH = [USERS_GET, USERS_POST, ORDERS_GET, ORDERS_POST]
SINGLE_INCLUDE_CASES = (
    ({"path": "/users/"}, [USERS_GET, USERS_POST]),
    ({"path": ["/users/", "/orders/"]}, NO_PATCH),
    ({"path_regex": "^/users/"}, [USERS_GET, USERS_POST, USER_ID_PATCH]),
    ({"tag": "Users"}, [USERS_GET, USERS_POST]),
    ({"tag": ["Users", "Orders"]}, [USERS_GET, USERS_POST, ORDERS_GET]),
    ({"tag_regex": ".+rs"}, [USERS_GET, USERS_POST, ORDERS_GET]),
    ({"method": "GET"}, [USERS_GET, ORDERS_GET]),
    ({"method": "get"}, [USERS_GET, ORDERS_GET]),
    ({"method": ["GET", "PATCH"]}, [USERS_GET, USER_ID_PATCH, ORDERS_GET]),
    ({"method_regex": "^P"}, [USERS_POST, USER_ID_PATCH, ORDERS_POST]),
    ({"method_regex": "get"}, [USERS_GET, ORDERS_GET]),
    ({"name": "GET /users/"}, [USERS_GET]),
    ({"name": ["GET /users/", "POST /orders/"]}, [USERS_GET, ORDERS_POST]),
    ({"name_regex": "^P.+ /(users|orders)/"}, [USERS_POST, USER_ID_PATCH, ORDERS_POST]),
    ({"name_regex": re.compile("^p.+ /(USERS|orders)/", re.IGNORECASE)}, [USERS_POST, USER_ID_PATCH, ORDERS_POST]),
    ({"operation_id": "getUsers"}, [USERS_GET]),
    ({"operation_id": ["getUsers", "patchUser"]}, [USERS_GET, USER_ID_PATCH]),
    ({"operation_id_regex": ".+Use.+"}, [USERS_GET, USER_ID_PATCH]),
)
MULTI_INCLUDE_CASES = [
    (({"path": "/users/"}, {"path": "/orders/"}), NO_PATCH),
    (({"path": ["/users/"]}, {"path": ["/orders/"]}), NO_PATCH),
    (({"path_regex": "^/users/$"}, {"path_regex": "^/orders/"}), NO_PATCH),
    (({"method": "POST"}, {"method": "GET"}), NO_PATCH),
    (({"method": ["POST"]}, {"method": ["GET"]}), NO_PATCH),
    (({"method_regex": "^P.+T$"}, {"method_regex": "^G"}), NO_PATCH),
    (({"name": "GET /users/"}, {"name": "GET /orders/"}), [USERS_GET, ORDERS_GET]),
    (({"name": ["GET /users/", "POST /users/"]}, {"name": ["GET /orders/", "POST /orders/"]}), NO_PATCH),
    (({"name_regex": "^P.+T /users/$"}, {"name_regex": "^G.+ /orders/$"}), [USERS_POST, ORDERS_GET]),
    (
        ({"path": "/users/", "method_regex": "GET|POST"}, {"name_regex": "^G.+ /orders/$"}),
        [USERS_GET, USERS_POST, ORDERS_GET],
    ),
]


def case_id(case):
    if isinstance(case[0], APIOperation):
        return "expected"

    def fmt_item(key, value):
        if isinstance(value, list):
            return f"{key}_list"
        if isinstance(value, str):
            return f"{key}={value}"
        return key

    def fmt_kwargs(kwargs):
        return ",".join(starmap(fmt_item, kwargs.items()))

    return "-".join(f"{kind}-{fmt_kwargs(kwargs)}" for kind, kwargs in case)


@pytest.mark.parametrize(
    ("chain", "expected"),
    [
        (
            [("include", kwargs)],
            selection,
        )
        for (kwargs, selection) in SINGLE_INCLUDE_CASES
    ]
    + [
        (
            [("exclude", kwargs)],
            [o for o in OPERATIONS if o not in selection],
        )
        for (kwargs, selection) in SINGLE_INCLUDE_CASES
    ]
    + [
        (
            [("include", kwargs) for kwargs in chain],
            selection,
        )
        for (chain, selection) in MULTI_INCLUDE_CASES
    ]
    + [
        (
            [("exclude", kwargs) for kwargs in chain],
            [o for o in OPERATIONS if o not in selection],
        )
        for (chain, selection) in MULTI_INCLUDE_CASES
    ]
    + [
        ([("include", {"path_regex": "^/u"}), ("exclude", {"method_regex": "..TCH|DELET"})], [USERS_GET, USERS_POST]),
        (
            [("include", {"name": "GET /orders/"}), ("exclude", {"method": "POST"}), ("exclude", {"path": "/users/"})],
            [ORDERS_GET],
        ),
        ([("include", {"method": "GET"}), ("exclude", {"path_regex": "^/users/"})], [ORDERS_GET]),
        (
            [
                ("include", {"path": "/users/"}),
                ("exclude", {"func": lambda ctx: ctx.operation.definition.raw.get("deprecated") is True}),
            ],
            [USERS_GET],
        ),
    ],
    ids=case_id,
)
def test_matchers(chain, expected):
    filter_set = filters.FilterSet()
    schema = SCHEMA
    for method, kwargs in chain:
        getattr(filter_set, method)(**kwargs)
        schema = getattr(schema, method)(**kwargs)
    assert applies_to(filter_set, OPERATIONS) == expected
    assert applies_to(schema.filter_set, OPERATIONS) == expected


def applies_to(filter_set, operations) -> list[APIOperation]:
    return [operation for operation in operations if filter_set.applies_to(operation=operation)]


def matcher_func(ctx):
    return True


@pytest.mark.parametrize(
    ("matchers", "expected"),
    [
        ([filters.Matcher.for_function(matcher_func)], "<Filter: [matcher_func]>"),
        ([filters.Matcher.for_function(lambda ctx: True)], "<Filter: [<lambda>]>"),
        ([filters.Matcher.for_value("method", "POST")], "<Filter: [method='POST']>"),
        (
            [filters.Matcher.for_value("method", "POST"), filters.Matcher.for_value("path", "/users/")],
            "<Filter: [method='POST' && path='/users/']>",
        ),
        ([filters.Matcher.for_regex("path", "^/u")], "<Filter: [path_regex=re.compile('^/u')]>"),
        (
            [filters.Matcher.for_regex("path", re.compile("^/u", re.IGNORECASE))],
            "<Filter: [path_regex=re.compile('^/u', re.IGNORECASE)]>",
        ),
    ],
)
def test_filter_repr(matchers, expected):
    assert repr(filters.Filter(matchers)) == expected


def test_matcher_repr():
    assert repr(filters.Matcher.for_value("method", "POST")) == "<Matcher: method='POST'>"


@pytest.mark.parametrize(
    ("args", "kwargs", "expected"),
    [
        (
            (matcher_func,),
            {},
            "[<Filter: [matcher_func]>]",
        ),
        (
            (matcher_func,),
            {"deprecated": True},
            "[<Filter: [is_deprecated]>, <Filter: [matcher_func]>]",
        ),
        (
            (),
            {"deprecated": True},
            "[<Filter: [is_deprecated]>]",
        ),
    ],
)
def test_exclude_custom(args, kwargs, expected):
    lazy_schema = schemathesis.pytest.from_fixture("name")
    schemas = [SCHEMA, lazy_schema]
    for schema in schemas:
        assert (
            repr(sorted(schema.exclude(*args, **kwargs).filter_set._excludes, key=lambda x: x.matchers[0].label))
            == expected
        )


def test_sanity_checks():
    with pytest.raises(IncorrectUsage, match=filters.ERROR_EMPTY_FILTER):
        filters.FilterSet().include()


def test_attach_filter_chain():
    def auth():
        pass

    filter_set = filters.FilterSet()
    filters.attach_filter_chain(auth, "apply_to", filter_set.include)
    assert auth.apply_to(method="GET", path="/users/") is auth
    assert not filter_set.is_empty()
    assert len(filter_set._includes) == 1
    assert repr(next(iter(filter_set._includes))) == "<Filter: [method='GET' && path='/users/']>"


@pytest.mark.parametrize("method", [filters.FilterSet.include, filters.FilterSet.exclude])
@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "foo"},
        {"func": matcher_func},
        {"func": matcher_func, "method": "POST"},
        {"func": lambda o: True},
    ],
)
def test_repeating_filter(method, kwargs):
    filter_set = filters.FilterSet()
    filter_set.include(**kwargs)
    with pytest.raises(IncorrectUsage, match=filters.ERROR_FILTER_EXISTS):
        method(filter_set, **kwargs)


def test_forbid_value_and_auth():
    filter_set = filters.FilterSet()
    with pytest.raises(IncorrectUsage, match=filters.ERROR_EXPECTED_AND_REGEX):
        filter_set.include(method="POST", method_regex="GET")


SUGGESTION_PATHS = {
    "/users": {"get": {"tags": ["Admin"], "operationId": "getUsers", "responses": {"200": {"description": "OK"}}}},
    "/orders": {"post": {"tags": ["Sales"], "operationId": "createOrder", "responses": {"200": {"description": "OK"}}}},
}


def _suggestion(ctx, **criteria):
    schema = ctx.openapi.load_schema(SUGGESTION_PATHS).include(**criteria)
    unmatched = schema.statistic.unmatched_filters
    assert len(unmatched) == 1, unmatched
    return unmatched[0].suggestion


@pytest.mark.parametrize(
    ("criteria", "expected"),
    [
        ({"name": "GET /uesrs"}, "GET /users"),
        ({"name": "get /users"}, "GET /users"),
        ({"name": "GET /nope"}, None),
        ({"path": "/oredrs"}, "/orders"),
        ({"method": "GTE"}, "GET"),
        ({"tag": "Admni"}, "Admin"),
        ({"operation_id": "getUesrs"}, "getUsers"),
        ({"name_regex": "^ZZZ"}, None),
    ],
    ids=["name-typo", "name-wrong-case", "name-unrelated", "path", "method", "tag", "operation-id", "regex"],
)
def test_filter_suggestions(ctx, criteria, expected):
    assert _suggestion(ctx, **criteria) == expected


def test_unmatched_filter_uses_schema_terms_not_cli_names(ctx):
    schema = ctx.openapi.load_schema(SUGGESTION_PATHS).exclude(name_regex="^ZZZ")
    assert schema.statistic.unmatched_filters == [
        UnmatchedFilter(
            include=False,
            criteria=[FilterCriterion(attribute="label", value="^ZZZ", is_regex=True)],
            suggestion=None,
            source="selection",
        )
    ]


@pytest.mark.parametrize(
    ("operation_config", "disabled"),
    [
        ({"include-path": "/a", "request-timeout": 5}, None),
        ({"include-path": "/b", "request-timeout": 5}, None),
        ({"include-path": "/a", "enabled": False}, "GET /a"),
        ({"include-path": "/b", "enabled": False}, "GET /b"),
    ],
    ids=["a-enabled", "b-enabled", "a-disabled", "b-disabled"],
)
@pytest.mark.parametrize(
    ("narrow", "selected"),
    [
        (lambda schema: schema, ["GET /a", "GET /b", "GET /c"]),
        (lambda schema: schema.include(path="/a"), ["GET /a"]),
        (lambda schema: schema.include(path="/a").include(path="/b"), ["GET /a", "GET /b"]),
        (lambda schema: schema.include(path_regex="a|b").exclude(path="/b"), ["GET /a"]),
        (lambda schema: schema.exclude(path="/a"), ["GET /b", "GET /c"]),
    ],
    ids=["no-filters", "include", "two-includes", "include-and-exclude", "exclude"],
)
def test_schema_filters_with_operations_config(ctx, operation_config, disabled, narrow, selected):
    config = schemathesis.Config.from_dict({"operations": [operation_config]})
    schema = narrow(ctx.openapi.load_schema({"/a": {"get": {}}, "/b": {"get": {}}, "/c": {"get": {}}}, config=config))
    assert [result.ok().label for result in schema.get_all_operations()] == [
        label for label in selected if label != disabled
    ]


@pytest.mark.parametrize("method", ["include", "exclude"])
def test_unmatched_schema_filter_is_reported_with_operations_config(ctx, method):
    config = schemathesis.Config.from_dict({"operations": [{"include-path": "/orders", "request-timeout": 5}]})
    schema = getattr(ctx.openapi.load_schema(SUGGESTION_PATHS, config=config), method)(path="/uesrs")
    assert schema.statistic.unmatched_filters == [
        UnmatchedFilter(
            include=method == "include",
            criteria=[FilterCriterion(attribute="path", value="/uesrs", is_regex=False)],
            suggestion="/users",
            source="selection",
        )
    ]


TAG_HIERARCHY = [
    {"name": "pets"},
    {"name": "cats", "parent": "pets"},
    {"name": "kittens", "parent": "cats"},
    {"name": "dogs", "parent": "pets"},
    {"name": "left", "parent": "right"},
    {"name": "right", "parent": "left"},
]


@pytest.mark.parametrize(
    ("method", "criteria", "expected"),
    [
        ("include", {"tag": "pets"}, ["GET /cats", "GET /kittens", "GET /dogs", "GET /pets"]),
        ("include", {"tag": "cats"}, ["GET /cats", "GET /kittens"]),
        ("include", {"tag_regex": "^pets$"}, ["GET /cats", "GET /kittens", "GET /dogs", "GET /pets"]),
        ("exclude", {"tag": "cats"}, ["GET /dogs", "GET /pets", "GET /cycle"]),
        ("exclude", {"tag": "pets"}, ["GET /cycle"]),
        ("include", {"tag": "right"}, ["GET /cycle"]),
    ],
    ids=["child-and-grandchild", "grandchild", "regex", "exclude-subtree", "exclude-root", "cycle"],
)
def test_tag_filter_matches_descendant_tags(ctx, method, criteria, expected):
    paths = {
        f"/{name}": {"get": {"tags": [tag], "responses": {"200": {"description": "OK"}}}}
        for name, tag in [
            ("cats", "cats"),
            ("kittens", "kittens"),
            ("dogs", "dogs"),
            ("pets", "pets"),
            ("cycle", "left"),
        ]
    }
    schema = getattr(ctx.openapi.load_schema(paths, version="3.2.0", tags=TAG_HIERARCHY), method)(**criteria)
    assert [result.ok().label for result in schema.get_all_operations()] == expected
