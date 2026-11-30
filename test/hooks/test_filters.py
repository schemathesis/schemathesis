from collections import defaultdict

import pytest
from hypothesis import strategies as st

import schemathesis
from schemathesis.engine import events
from schemathesis.engine.run import PhaseName
from schemathesis.generation import GenerationMode
from schemathesis.generation.value import GeneratedValue
from schemathesis.hooks import GLOBAL_HOOK_DISPATCHER, HookContext
from test.utils import EventStream, run_given


def register_default(dispatcher):
    @dispatcher.hook.apply_to(method="GET")
    def before_process_path(context, path, methods):
        pass


def register_named(dispatcher):
    exec("""
@dispatcher.hook("before_process_path").apply_to(method="GET")
def custom_name(context, path, methods):
    pass
    """)


@pytest.mark.parametrize(
    "dispatcher_factory",
    [lambda r: r.getfixturevalue("openapi_30"), lambda _: schemathesis],
    ids=["schema", "global"],
)
@pytest.mark.parametrize("register", [register_default, register_named])
def test_invalid_hook(request, dispatcher_factory, register):
    dispatcher = dispatcher_factory(request)

    with pytest.raises(ValueError) as exc_info:
        register(dispatcher)

    assert str(exc_info.value) == "Filters are not applicable to this hook: `before_process_path`"

    # Invalid hooks should not mutate global state
    with pytest.raises(ValueError) as exc_info:
        register(dispatcher)


@pytest.mark.parametrize("is_include", [True, False])
def test_simple_filter(ctx, is_include):
    api = ctx.openapi.apps.payload()
    schema = schemathesis.openapi.from_url(api.schema_url)

    if is_include:

        @schema.hook.apply_to(name="POST /api/payload")
        def map_body(context, body):
            return 42

        @schema.hook.apply_to(name="POST /api/payload")
        def filter_body(context, body):
            return True
    else:

        @schema.hook.skip_for(name="POST /api/payload")
        def map_body(context, body):
            return 42

        @schema.hook.skip_for(name="POST /api/payload")
        def filter_body(context, body):
            return True

        @schema.hook.skip_for(name="POST /api/payload")
        def flatmap_body(context, body):
            return True

        @schema.hook.skip_for(name="POST /api/payload")
        def before_generate_body(context, body):
            return True

    @run_given(case=schema["/api/payload"]["POST"].as_strategy(), max_examples=10)
    def test(case):
        if is_include:
            assert case.body == 42
        else:
            assert case.body != 42


def test_map_case_filter(ctx, cli, snapshot_cli):
    api = ctx.openapi.apps.success()
    # The filter matches no operation, so none of these hooks run.
    module = ctx.write_pymodule(
        r"""
@schemathesis.hook.apply_to(path_regex=r"/fake/path")
def map_case(ctx, case):
    1 / 0

@schemathesis.hook.apply_to(path_regex=r"/fake/path")
def filter_case(ctx, case):
    1 / 0

@schemathesis.hook.apply_to(path_regex=r"/fake/path")
def flatmap_case(ctx, case):
    1 / 0

@schemathesis.hook.apply_to(path_regex=r"/fake/path")
def before_generate_case(ctx, case):
    1 / 0


try:
    @schemathesis.hook("before_process_path").apply_to(method="GET")
    def custom_name(context, path, methods):
        pass
except:
    pass
"""
    )
    assert cli.run(api.schema_url, "--phases=fuzzing", "--max-examples=1", hooks=module) == snapshot_cli


def multiple_skip_for(schema):
    exec("""
@schema.hook.skip_for(name="first").skip_for(name="second")
def map_body(ctx, body):
    return 42
    """)


def multiple_apply_to(schema):
    exec("""
@schema.hook.apply_to(method="POST").apply_to(path="/api/payload")
def map_body(ctx, body):
    return 42
    """)


@pytest.mark.parametrize("hook", [multiple_skip_for, multiple_apply_to])
def test_filter_combo(ctx, hook):
    api = ctx.openapi.apps.payload()
    schema = schemathesis.openapi.from_url(api.schema_url)
    hook(schema)

    @run_given(case=schema["/api/payload"]["POST"].as_strategy(), max_examples=10)
    def test(case):
        assert case.body == 42


def test_filter_body_works_in_negative_mode(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "post": {
                    "requestBody": ctx.openapi.request_body({"type": "object"}),
                }
            }
        }
    )

    @schema.hook("before_generate_body")
    def inject(context, strategy):
        # Mix GeneratedValue-wrapped bytes (as syntax-level fuzzing does) with normal values
        return st.one_of(
            st.just(GeneratedValue(value=b"\xff", meta=None)),
            st.just(GeneratedValue(value={"key": "value"}, meta=None)),
        )

    @schema.hook("filter_body")
    def reject_bytes(context, body):
        return not isinstance(body, bytes)

    @run_given(case=schema["/test"]["POST"].as_strategy(generation_mode=GenerationMode.NEGATIVE), max_examples=5)
    def inner(case):
        assert not isinstance(case.body, bytes)


def _build_operation(ctx, operation_id, path):
    op = {"operationId": operation_id, "responses": {"200": {"description": "OK"}}}
    schema = ctx.openapi.load_schema({path: {"post": op}})
    return schema[path]["POST"]


# Each hook registered with a different apply_to filter must receive its own filter_set
def test_multiple_apply_to_have_distinct_filters(ctx):
    @schemathesis.hook.apply_to(operation_id="operationA")
    def before_call(context, case, **kwargs):
        pass

    hook_a = before_call

    @schemathesis.hook.apply_to(operation_id="operationB")
    def before_call(context, case, **kwargs):  # noqa: F811
        pass

    hook_b = before_call

    assert hook_a.filter_set is not hook_b.filter_set

    ctx_a = HookContext(operation=_build_operation(ctx, "operationA", "/a"))
    ctx_b = HookContext(operation=_build_operation(ctx, "operationB", "/b"))
    ctx_other = HookContext(operation=_build_operation(ctx, "operationC", "/c"))

    assert list(GLOBAL_HOOK_DISPATCHER.applicable("before_call", ctx_a)) == [hook_a]
    assert list(GLOBAL_HOOK_DISPATCHER.applicable("before_call", ctx_b)) == [hook_b]
    assert list(GLOBAL_HOOK_DISPATCHER.applicable("before_call", ctx_other)) == []


# Mixing apply_to and skip_for across multiple hooks must keep filters independent
def test_multiple_apply_to_with_skip_for(ctx):
    @schemathesis.hook.apply_to(operation_id="opInclude")
    def before_call(context, case, **kwargs):
        pass

    hook_include = before_call

    @schemathesis.hook.skip_for(operation_id="opExclude")
    def before_call(context, case, **kwargs):  # noqa: F811
        pass

    hook_exclude = before_call

    ctx_include = HookContext(operation=_build_operation(ctx, "opInclude", "/include"))
    ctx_exclude = HookContext(operation=_build_operation(ctx, "opExclude", "/exclude"))
    ctx_other = HookContext(operation=_build_operation(ctx, "opOther", "/other"))

    assert list(GLOBAL_HOOK_DISPATCHER.applicable("before_call", ctx_include)) == [hook_include, hook_exclude]
    assert list(GLOBAL_HOOK_DISPATCHER.applicable("before_call", ctx_exclude)) == []
    assert list(GLOBAL_HOOK_DISPATCHER.applicable("before_call", ctx_other)) == [hook_exclude]


@pytest.mark.parametrize(
    ("select", "expected"),
    [
        (lambda hook: hook.apply_to(generation_mode="negative"), GenerationMode.NEGATIVE),
        (lambda hook: hook.skip_for(generation_mode=GenerationMode.NEGATIVE), GenerationMode.POSITIVE),
    ],
    ids=["apply_to", "skip_for"],
)
def test_case_hooks_filtered_by_generation_mode(ctx, select, expected):
    api = ctx.openapi.apps.payload()
    schema = schemathesis.openapi.from_url(api.schema_url)
    seen = defaultdict(set)

    @select(schemathesis.hook)
    def before_call(context, case, **kwargs):
        seen["before_call"].add(case.generation_mode)

    @select(schema.hook)
    def filter_case(context, case):
        seen["filter_case"].add(case.generation_mode)
        return True

    @select(schema.hook)
    def map_case(context, case):
        seen["map_case"].add(case.generation_mode)
        return case

    @select(schema.hook)
    def flatmap_case(context, case):
        seen["flatmap_case"].add(case.generation_mode)
        return st.just(case)

    @select(schema.hook)
    def after_call(context, case, response):
        seen["after_call"].add(case.generation_mode)

    @select(schema.hook)
    def after_validate(context, case, response, results):
        seen["after_validate"].add(case.generation_mode)

    stream = EventStream(
        schema, phases=[PhaseName.COVERAGE, PhaseName.FUZZING], modes=list(GenerationMode), max_examples=10
    ).execute()

    assert [str(event.value) for event in stream.find_all(events.NonFatalError)] == []
    assert seen == {
        name: {expected}
        for name in ("before_call", "filter_case", "map_case", "flatmap_case", "after_call", "after_validate")
    }


def test_component_hook_filtered_by_generation_mode(ctx):
    schema = ctx.openapi.load_schema(
        {
            "/test": {
                "post": {
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            }
        }
    )
    operation = schema["/test"]["POST"]
    seen = set()

    @schema.hook.apply_to(generation_mode="positive")
    def map_body(context, body):
        return {"repaired": True}

    @run_given(
        case=st.one_of(
            operation.as_strategy(generation_mode=GenerationMode.POSITIVE),
            operation.as_strategy(generation_mode=GenerationMode.NEGATIVE),
        ),
        max_examples=20,
    )
    def test(case):
        seen.add(case.generation_mode)
        assert (case.body == {"repaired": True}) == (case.generation_mode == GenerationMode.POSITIVE)

    assert seen == set(GenerationMode)


@pytest.mark.parametrize(
    ("name", "mode", "message"),
    [
        (
            "before_generate_case",
            "positive",
            "The `generation_mode` filter is not applicable to this hook: `before_generate_case`",
        ),
        (
            "before_init_operation",
            "positive",
            "The `generation_mode` filter is not applicable to this hook: `before_init_operation`",
        ),
        (
            "before_add_examples",
            "positive",
            "The `generation_mode` filter is not applicable to this hook: `before_add_examples`",
        ),
        ("map_case", "invalid", "'invalid' is not a valid GenerationMode"),
    ],
)
def test_invalid_generation_mode_filter(name, mode, message):
    with pytest.raises(ValueError) as exc_info:
        schemathesis.hook(name).apply_to(generation_mode=mode)(lambda context, value: value)

    assert str(exc_info.value) == message


def test_function_filters_without_generation_mode_receive_hook_context(ctx):
    api = ctx.openapi.apps.payload()
    schema = schemathesis.openapi.from_url(api.schema_url)
    received = defaultdict(set)

    def accept(name):
        def check(context):
            received[name].add(type(context))
            return True

        return check

    @schemathesis.hook.apply_to(accept("before_call"))
    def before_call(context, case, **kwargs):
        pass

    @schema.hook.apply_to(accept("filter_case"))
    def filter_case(context, case):
        return True

    @schema.hook.apply_to(accept("map_case"))
    def map_case(context, case):
        return case

    stream = EventStream(schema, phases=[PhaseName.COVERAGE, PhaseName.FUZZING], max_examples=10).execute()

    assert [str(event.value) for event in stream.find_all(events.NonFatalError)] == []
    assert received == {name: {HookContext} for name in ("before_call", "filter_case", "map_case")}
