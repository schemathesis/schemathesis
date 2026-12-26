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


def test_soap_state_machine(testdir, ctx):
    server = ctx.soap.serve(tickets.tickets())
    testdir.makepyfile(
        f"""
import schemathesis

schema = schemathesis.soap.from_url("{server.wsdl_url}")
TestTickets = schema.as_state_machine().TestCase
"""
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([r".*SOAP fault `Server`: No GetReceipt.*"])
