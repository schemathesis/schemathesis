from textwrap import indent

import pytest

from schemathesis.generation.modes import GenerationMode


@pytest.fixture(params=["petstore_v2.yaml", "petstore_v3.yaml"])
def testdir(request, testdir):
    def make_petstore_test(*args, **kwargs):
        kwargs["schema_name"] = request.param
        kwargs["generation_modes"] = [GenerationMode.POSITIVE]
        testdir.make_test(*args, **kwargs)

    testdir.make_petstore_test = make_petstore_test

    def assert_petstore(passed=1, tests_num=6, skipped=0):
        result = testdir.runpytest("-v", "-s")
        result.assert_outcomes(passed=passed, skipped=skipped)
        result.stdout.re_match_lines([rf"Hypothesis calls: {tests_num}"])

    testdir.assert_petstore = assert_petstore

    return testdir


def test_pet(testdir):
    testdir.make_petstore_test(
        """
@schema.include(path_regex="/pet$").parametrize()
@settings(max_examples=5, deadline=None, suppress_health_check=list(HealthCheck))
def test_(request, case):
    request.config.HYPOTHESIS_CASES += 1
    assert_str(case.body["name"])
    assert_list(case.body["photoUrls"])
    assert_requests_call(case)
"""
    )
    result = testdir.runpytest("-v", "-s", "--hypothesis-verbosity=verbose")
    result.assert_outcomes(passed=2)


def test_update_pet(testdir):
    testdir.make_petstore_test(
        """
@schema.include(method="POST", path_regex="/pet/{petId}$").parametrize()
@settings(max_examples=5, deadline=None, suppress_health_check=[HealthCheck.filter_too_much, HealthCheck.too_slow])
def test_(request, case):
    assume(case.body is not NOT_SET)
    assume("name" in case.body)
    assume("status" in case.body)
    request.config.HYPOTHESIS_CASES += 1
    if not hasattr(case.meta.phase.data, "description"):
        assert_int(case.path_parameters["petId"])
        assert_str(case.body["name"])
        assert_str(case.body["status"])
    assert_requests_call(case)
"""
    )
    testdir.assert_petstore(tests_num=11)


def test_delete_order(testdir):
    testdir.make_petstore_test(
        """
@schema.include(method="DELETE", path_regex="/store/order/{orderId}$").parametrize()
@settings(max_examples=5, suppress_health_check=[HealthCheck.filter_too_much, HealthCheck.too_slow], deadline=None)
def test_(request, case):
    request.config.HYPOTHESIS_CASES += 1
    if not hasattr(case.meta.phase.data, "description"):
        assert_int(case.path_parameters["orderId"])
        assert case.path_parameters["orderId"] >= 1
    assert_requests_call(case)
"""
    )
    testdir.assert_petstore(tests_num=9)


@pytest.mark.parametrize(
    ("include", "checks", "passed", "tests_num"),
    [
        pytest.param(
            'path_regex="/pet/findByStatus$"',
            """assert_list(case.query["status"])
for item in case.query["status"]:
    assert item in ("available", "pending", "sold")""",
            1,
            9,
            id="find_by_status",
        ),
        pytest.param('path_regex="/pet/findByTags$"', 'assert_list(case.query["tags"])', 1, 7, id="find_by_tag"),
        pytest.param(
            'method="GET", path_regex="/pet/{petId}$"',
            """if not hasattr(case.meta.phase.data, "description"):
    assert_int(case.path_parameters["petId"])""",
            1,
            9,
            id="get_pet",
        ),
        pytest.param(
            'method="DELETE", path_regex="/pet/{petId}$"',
            """if not hasattr(case.meta.phase.data, "description"):
    assert_int(case.path_parameters["petId"])
    assert_str(case.headers["api_key"])""",
            1,
            9,
            id="delete_pet",
        ),
        pytest.param(
            'path_regex="/store/inventory$"',
            """assert not case.path_parameters
assert case.body is NOT_SET
assert not case.query""",
            1,
            6,
            id="get_inventory",
        ),
        pytest.param('path_regex="/store/order$"', "", 1, 32, id="create_order"),
        pytest.param(
            'method="GET", path_regex="/store/order/{orderId}$"',
            """if not hasattr(case.meta.phase.data, "description"):
    assert_int(case.path_parameters["orderId"])
    assert case.path_parameters["orderId"] in range(1, 11)""",
            1,
            9,
            id="get_order",
        ),
        pytest.param('path_regex="/user$"', "assert isinstance(case.body, dict)", 1, 35, id="create_user"),
        pytest.param('path_regex="/user/createWith"', "assert_list(case.body)", 2, 72, id="create_multiple_users"),
        pytest.param(
            'path_regex="/user/login"',
            """assert_str(case.query["username"])
assert_str(case.query["password"])""",
            1,
            6,
            id="login",
        ),
        pytest.param(
            'path_regex="/user/logout"',
            """assert not case.path_parameters
assert case.body is NOT_SET
assert not case.query""",
            1,
            2,
            id="logout",
        ),
        pytest.param(
            'method="GET", path_regex="/user/{username}$"',
            'assert_str(case.path_parameters["username"])',
            1,
            6,
            id="get_user",
        ),
        pytest.param(
            'method="PUT", path_regex="/user/{username}$"',
            """assert_str(case.path_parameters["username"])
assert isinstance(case.body, dict)""",
            1,
            35,
            id="update_user",
        ),
        pytest.param(
            'method="DELETE", path_regex="/user/{username}$"',
            'assert_str(case.path_parameters["username"])',
            1,
            6,
            id="delete_user",
        ),
    ],
)
def test_generated_case(testdir, include, checks, passed, tests_num):
    testdir.make_petstore_test(
        f"""
@schema.include({include}).parametrize()
@settings(max_examples=5, deadline=None)
def test_(request, case):
    request.config.HYPOTHESIS_CASES += 1
{indent(checks, "    ")}
    assert_requests_call(case)
"""
    )
    testdir.assert_petstore(passed, tests_num)
