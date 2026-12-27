import pytest

from test.apps.catalog.soap import tickets


@pytest.mark.parametrize("args", [(), ("-n", "2")], ids=["one-process", "xdist"])
def test_soap_operations_are_parametrized(testdir, ctx, args):
    server = ctx.soap.serve(tickets.failing_tickets())
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings

schema = schemathesis.soap.from_url("{server.wsdl_url}")

@schema.exclude(name="Tickets.OpenTicket").parametrize()
@settings(max_examples=1, database=None)
def test_api(case):
    case.call_and_validate()
"""
    )
    result = testdir.runpytest("-v", *args)
    result.assert_outcomes(failed=2)
    result.stdout.re_match_lines_random(
        [
            r".*FAILED.*test_api\[Tickets.CloseTicket\].*",
            r".*FAILED.*test_api\[Tickets.GetReceipt\].*",
            r".*SOAP fault `Server`: Out of memory.*",
        ]
    )


def test_soap_configured_values_are_sent(testdir, ctx):
    server = ctx.soap.serve(tickets.tickets(session_token="S-1"))
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings

config = schemathesis.Config.from_dict({{"parameters": {{"body.$header.Session.token": "S-1"}}}})
schema = schemathesis.soap.from_url("{server.wsdl_url}", config=config)

@schema.include(name="Tickets.OpenTicket").parametrize()
@settings(max_examples=5, database=None)
def test_api(case):
    assert case.call().status_code == 200
"""
    )
    testdir.runpytest().assert_outcomes(passed=1)


def test_soap_state_machine(testdir, ctx):
    server = ctx.soap.serve(tickets.tickets())
    testdir.makepyfile(
        f"""
import schemathesis
from schemathesis import GenerationMode

schema = schemathesis.soap.from_url("{server.wsdl_url}")
schema.config.generation.update(modes=[GenerationMode.POSITIVE])
TestTickets = schema.as_state_machine().TestCase
"""
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([r".*SOAP fault `Server`: No GetReceipt.*"])


@pytest.mark.parametrize("is_enabled", [True, False])
def test_soap_service_that_ignores_credentials(testdir, ctx, is_enabled):
    server = ctx.soap.serve(tickets.tickets())
    config = {"checks": {"ignored_auth": {"enabled": True}}} if is_enabled else {}
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import settings

config = schemathesis.Config.from_dict({config})
schema = schemathesis.soap.from_url("{server.wsdl_url}", config=config)

@schema.auth()
class Login:
    def get(self, case, context):
        return "T-1"

    def set(self, case, data, context):
        case.headers["X-Token"] = data

@schema.include(name="Tickets.OpenTicket").parametrize()
@settings(max_examples=5, database=None)
def test_api(case):
    case.call_and_validate()
"""
    )
    result = testdir.runpytest()
    if not is_enabled:
        result.assert_outcomes(passed=1)
        return
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([r".*API accepts requests without authentication", r".*# without credentials"])
