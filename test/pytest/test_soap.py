import pytest

from test.apps.catalog.soap import orders


@pytest.mark.parametrize("args", [(), ("-n", "2")], ids=["one-process", "xdist"])
def test_soap_operations_are_parametrized(testdir, ctx, args):
    server = ctx.soap.serve(orders.orders("crash_on_nil"))
    testdir.makepyfile(
        f"""
import schemathesis
from hypothesis import Phase, settings

schema = schemathesis.soap.from_url("{server.wsdl_url}")

@schema.exclude(name="Orders.CancelOrder").parametrize()
@settings(max_examples=30, derandomize=True, database=None)
def test_api(case):
    case.call_and_validate()
"""
    )
    result = testdir.runpytest("-v", *args)
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.re_match_lines([r".*test_api\[Orders.GetOrder\].*FAILED.*|.*FAILED.*test_api\[Orders.GetOrder\].*"])
    result.stdout.re_match_lines([r".*SOAP fault `Server`: TypeError.*"])


def test_soap_state_machine(testdir, ctx):
    server = ctx.soap.serve(orders.tickets(crash_on_close=True))
    testdir.makepyfile(
        f"""
import schemathesis

schema = schemathesis.soap.from_url("{server.wsdl_url}")
TestTickets = schema.as_state_machine().TestCase
"""
    )
    result = testdir.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.re_match_lines([r".*SOAP fault `Server`: KeyError: 'assignee'.*"])
