import json

import pytest

import schemathesis.checks
from schemathesis.checks import max_response_time, not_a_server_error, run_checks
from schemathesis.config import ChecksConfig, SchemathesisConfig
from schemathesis.core.failures import CustomFailure, FailureGroup, ResponseTimeExceeded, ServerError
from schemathesis.engine.recorder import ScenarioRecorder
from test.utils import check_context, make_case


@pytest.mark.parametrize(
    ("limit", "elapsed", "expected"),
    [
        (None, 10.0, None),
        (None, 10.5, ("GET /path", "Actual: 10500.00ms\nLimit: 10000.00ms", 10.5, 10.0)),
        (0.25, 0.25, None),
        (0.25, 0.3, ("GET /path", "Actual: 300.00ms\nLimit: 250.00ms", 0.3, 0.25)),
    ],
    ids=["default-limit-reached", "default-limit-exceeded", "limit-reached", "limit-exceeded"],
)
def test_max_response_time(ctx, swagger_20, response_factory, limit, elapsed, expected):
    config = ChecksConfig.from_dict({} if limit is None else {"max_response_time": limit})
    response = response_factory.core(elapsed=elapsed)
    case = make_case(ctx, swagger_20, {})
    if expected is None:
        assert max_response_time(check_context(config), response, case) is None
    else:
        with pytest.raises(ResponseTimeExceeded) as exc_info:
            max_response_time(check_context(config), response, case)
        failure = exc_info.value
        assert (failure.operation, failure.message, failure.elapsed, failure.deadline) == expected


@pytest.mark.parametrize(
    ("source", "included_check_names", "elapsed", "expected"),
    [
        ("", ["all"], 11.0, None),
        ("[checks]\nmax_response_time = 5\n", ["not_a_server_error"], 6.0, ["Actual: 6000.00ms\nLimit: 5000.00ms"]),
    ],
    ids=["all-checks-without-limit", "other-checks-with-limit"],
)
def test_check_selection_leaves_max_response_time_to_its_limit(
    ctx, response_factory, source, included_check_names, elapsed, expected
):
    config = SchemathesisConfig.from_str(source)
    config.projects.override.checks.update(included_check_names=included_check_names)
    case = ctx.openapi.load_operation("GET /test", config=config).Case()
    response = response_factory.core(elapsed=elapsed)
    if expected is None:
        assert case.validate_response(response) is None
    else:
        with pytest.raises(FailureGroup) as exc_info:
            case.validate_response(response)
        assert [failure.message for failure in exc_info.value.exceptions] == expected


def test_run_checks_reports_kept_failures_and_custom_assertions(ctx, response_factory):
    schema = ctx.openapi.load_schema({"/foo": {"get": {}}})

    @schema.hooks.hook
    def filter_failure(context, failure, case, response):
        return not (isinstance(failure, ServerError) and failure.status_code == 502)

    def server_errors(ctx, response, case):
        raise FailureGroup(
            [ServerError(operation="GET /foo", status_code=502), ServerError(operation="GET /foo", status_code=503)]
        )

    def dropped(ctx, response, case):
        raise ServerError(operation="GET /foo", status_code=502)

    def custom(ctx, response, case):
        raise AssertionError("broken")

    def passing(ctx, response, case):
        return None

    case = schema["/foo"]["GET"].Case()
    recorder = ScenarioRecorder(label="run-checks")
    recorder.record_case(parent_id=None, case=case, transition=None, is_transition_applied=False)
    failures = []
    successes = []
    run_checks(
        case=case,
        response=response_factory.core(),
        ctx=check_context(recorder=recorder),
        checks=[server_errors, dropped, custom, passing],
        on_failure=lambda name, collected, failure: failures.append((name, failure)),
        on_success=lambda name, case: successes.append((name, case.id)),
    )

    (server_errors_name, server_error), (custom_name, custom) = failures
    assert (
        (server_errors_name, type(server_error), server_error.operation, server_error.status_code),
        (custom_name, type(custom), custom.operation, custom.title, custom.message),
    ) == (
        ("server_errors", ServerError, "GET /foo", 503),
        ("custom", CustomFailure, "GET /foo", "Custom check failed: `custom`", "broken"),
    )
    assert successes == [("dropped", case.id), ("passing", case.id)]
    assert recorder.filtered_failures == {case.id: 2}


@pytest.mark.parametrize("value", [500, 502])
def test_not_a_server_error(ctx, value, swagger_20, response_factory):
    response = response_factory.requests()
    response.status_code = value
    case = make_case(ctx, swagger_20, {})
    with pytest.raises(AssertionError) as exc_info:
        not_a_server_error(check_context(), response, case)
    assert exc_info.type.__name__ == "ServerError"


PLAIN_TRACEBACK = """Traceback (most recent call last):
  File "/usr/local/lib/python3.12/site-packages/starlette/routing.py", line 73, in app
    response = await func(request)
               ^^^^^^^^^^^^^^^^^^^
  File "/app/services/recipes.py", line 182, in create_one
    self.session.commit()
  File "/usr/local/lib/python3.12/site-packages/sqlalchemy/orm/session.py", line 1969, in commit
    trans.commit(_to_root=True)
sqlalchemy.exc.IntegrityError: (sqlite3.IntegrityError) UNIQUE constraint failed: recipes.slug"""

CHAINED_TRACEBACK = """Traceback (most recent call last):
  File "/app/repos/recipes.py", line 96, in create
    document = self.model(**data)
KeyError: 'slug'

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/app/routes/recipes.py", line 332, in create_one
    return self.service.create_one(data)
  File "/app/services/recipes.py", line 182, in create_one
    raise ValueError(f"Invalid recipe: {data}")
ValueError: Invalid recipe: {}
"""

# The debugger page repeats the traceback: HTML-escaped in a text area and verbatim in a trailing comment.
DEBUGGER_PAGE = """<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN"
  "http://www.w3.org/TR/html4/loose.dtd">
<html>
  <head>
    <title>OverflowError: Python int too large to convert to SQLite INTEGER // Werkzeug Debugger</title>
  </head>
  <body style="background-color: #fff">
    <textarea cols="50" rows="10" name="code" readonly>Traceback (most recent call last):
  File &quot;/app/demo_server/api/blog/endpoints/posts.py&quot;, line 33, in get
    posts_page = posts_query.paginate(page, per_page)
  File &quot;/usr/local/lib/python3.9/site-packages/sqlalchemy/engine/default.py&quot;, line 608, in do_execute
    cursor.execute(statement, parameters)
OverflowError: Python int too large to convert to SQLite INTEGER</textarea>
  </body>
</html>

<!--

Traceback (most recent call last):
  File "/app/demo_server/api/blog/endpoints/posts.py", line 33, in get
    posts_page = posts_query.paginate(page, per_page)
  File "/usr/local/lib/python3.9/site-packages/sqlalchemy/engine/default.py", line 608, in do_execute
    cursor.execute(statement, parameters)
OverflowError: Python int too large to convert to SQLite INTEGER

-->
"""

JAVA_STACK_TRACE = """java.lang.ArrayIndexOutOfBoundsException: Index 0 out of bounds for length 0
\tat org.owasp.webgoat.lessons.xss.CrossSiteScriptingQuiz.completed(CrossSiteScriptingQuiz.java:56)
\tat java.base/jdk.internal.reflect.DirectMethodHandleAccessor.invoke(DirectMethodHandleAccessor.java:103)
\tat java.base/java.lang.reflect.Method.invoke(Method.java:580)"""

SERIALIZED_JAVA_EXCEPTION = {
    "cause": None,
    "stackTrace": [
        {
            "classLoaderName": None,
            "moduleName": None,
            "moduleVersion": None,
            "methodName": "getAverageAge",
            "fileName": "MongoDBPersonRepository.java",
            "lineNumber": 133,
            "className": "com.mongodb.starter.repositories.MongoDBPersonRepository",
            "nativeMethod": False,
        },
        {
            "classLoaderName": None,
            "moduleName": None,
            "moduleVersion": None,
            "methodName": "getAverageAge",
            "fileName": "PersonServiceImpl.java",
            "lineNumber": 79,
            "className": "com.mongodb.starter.services.PersonServiceImpl",
            "nativeMethod": False,
        },
    ],
    "message": 'Cannot invoke "AverageAgeDTO.averageAge()" because the return value of "first()" is null',
    "localizedMessage": 'Cannot invoke "AverageAgeDTO.averageAge()" because the return value of "first()" is null',
    "suppressed": [],
}


@pytest.mark.parametrize(
    ("content", "content_type", "origin", "message"),
    [
        (
            PLAIN_TRACEBACK.encode(),
            "text/plain",
            "IntegrityError:/usr/local/lib/python3.12/site-packages/sqlalchemy/orm/session.py:commit",
            PLAIN_TRACEBACK,
        ),
        (
            CHAINED_TRACEBACK.encode(),
            "text/plain",
            "ValueError:/app/services/recipes.py:create_one",
            CHAINED_TRACEBACK[CHAINED_TRACEBACK.rindex("Traceback") :].strip(),
        ),
        (
            DEBUGGER_PAGE.encode(),
            "text/html",
            "OverflowError:/usr/local/lib/python3.9/site-packages/sqlalchemy/engine/default.py:do_execute",
            DEBUGGER_PAGE[DEBUGGER_PAGE.rindex("Traceback") : DEBUGGER_PAGE.rindex("-->")].strip(),
        ),
        (
            b'{"detail":{"message":"Unknown Error","error":true,"exception":"AssertionError"}}',
            "application/json",
            "AssertionError",
            "",
        ),
        (
            b'{"error": "PostgreSQL text fields cannot contain NUL (0x00) bytes", "exception": "DataError"}',
            "application/json",
            "DataError",
            "",
        ),
        (
            b'{"detail":{"message":"Recipe already exists","error":true,"exception":null}}',
            "application/json",
            None,
            "",
        ),
        (b'{"detail":"An unexpected error occurred.","request_id":"a6f51a24"}', "application/json", None, ""),
        (b"Internal Server Error", "text/plain", None, ""),
        (PLAIN_TRACEBACK.rsplit("\n", 1)[0].encode(), "text/plain", None, ""),
        (b"<pre>Traceback (most recent call last):\n</pre>", "text/html", None, ""),
        (b'Unhandled "exception" in handler', "text/plain", None, ""),
        (b'[{"exception": "ValueError"}]', "application/json", None, ""),
        (b'{"exception": "Something went wrong"}', "application/json", None, ""),
        (
            json.dumps(
                {
                    "timestamp": "2026-11-13T05:54:20.877+00:00",
                    "status": 500,
                    "error": "Internal Server Error",
                    "trace": JAVA_STACK_TRACE,
                    "path": "/WebGoat/CrossSiteScripting/quiz",
                }
            ).encode(),
            "application/json",
            "ArrayIndexOutOfBoundsException:org.owasp.webgoat.lessons.xss.CrossSiteScriptingQuiz.completed",
            JAVA_STACK_TRACE,
        ),
        (
            json.dumps(SERIALIZED_JAVA_EXCEPTION).encode(),
            "application/json",
            "com.mongodb.starter.repositories.MongoDBPersonRepository.getAverageAge",
            "",
        ),
        (
            b'{"error": "Internal Server Error", "trace": "4bf92f3577b34da6a3ce929d0e0e4736"}',
            "application/json",
            None,
            "",
        ),
        (b'{"stackTrace": [{"fileName": "app.js", "lineNumber": 10}]}', "application/json", None, ""),
    ],
    ids=[
        "traceback",
        "chained-traceback",
        "debugger-page",
        "nested-exception-name",
        "exception-name",
        "no-exception-name",
        "request-id-only",
        "plain-text",
        "truncated-traceback",
        "traceback-header-only",
        "exception-word-in-text",
        "exception-field-in-array",
        "exception-field-with-sentence",
        "java-stack-trace",
        "serialized-java-exception",
        "trace-id-field",
        "stack-trace-without-class-names",
    ],
)
def test_server_error_identified_by_crash_in_body(
    ctx, swagger_20, response_factory, content, content_type, origin, message
):
    response = response_factory.core(status_code=500, content=content, content_type=content_type)
    case = make_case(ctx, swagger_20, {})
    with pytest.raises(ServerError) as exc_info:
        not_a_server_error(check_context(), response, case)
    assert (exc_info.value.origin, exc_info.value.message) == (origin, message)


@pytest.mark.parametrize("status_code", [200, 500], ids=["success", "server-error"])
def test_public_check_context_without_class_checks(ctx, swagger_20, response_factory, status_code):
    context = schemathesis.CheckContext(
        override=None, auth=None, headers=None, config=ChecksConfig(), transport_kwargs=None
    )
    response = response_factory.core(status_code=status_code)
    case = make_case(ctx, swagger_20, {})
    if status_code == 200:
        assert not_a_server_error(context, response, case) is None
    else:
        with pytest.raises(ServerError) as exc_info:
            not_a_server_error(context, response, case)
        assert (exc_info.value.operation, exc_info.value.status_code) == ("GET /path", 500)


def test_module_access():
    # Resolved through the module's `__getattr__`.
    _ = schemathesis.checks.negative_data_rejection
    assert "negative_data_rejection" in dir(schemathesis.checks)
