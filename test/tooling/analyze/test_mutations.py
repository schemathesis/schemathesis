import pytest

from scripts.analyze.metrics import analyze
from test.tooling.analyze.helpers import scenario, write_run

ONE_MUTATION = {"mutations": [{"operator": "change_type", "channel": "schema"}]}


def _case(data, *, components=("body",), method="POST", mode="negative", component_mode=None, phase="fuzzing"):
    return {
        "value": {
            "method": method,
            "meta": {
                "generation": {"mode": mode, "time": 0.01},
                "components": {name: {"mode": component_mode or mode} for name in components},
                "phase": {"name": phase, "data": data},
            },
        }
    }


def _negative_case(case_id, operator, response_status, *, location="body", extra_mutations=()):
    mutations = [
        {"operator": operator, "channel": "schema", "schema_pointer": "", "keywords": ["type"], "parameter": "x"}
    ]
    mutations.extend(extra_mutations)
    return {case_id: _case({"mutations": mutations}, components=(location,))}, {
        case_id: {"response": {"status_code": response_status, "elapsed": 0.05}}
    }


def _analyze(tmp_path, label, cases, interactions):
    path = tmp_path / "run.ndjson"
    started = {"PhaseStarted": {"phase": {"name": "fuzzing"}, "timestamp": 100.0}}
    write_run(path, [started, scenario(label, cases, interactions)])
    return analyze(path)


def _analyze_one(tmp_path, case, *, label="POST /w", status=422):
    return _analyze(tmp_path, label, {"c1": case}, {"c1": {"response": {"status_code": status}}})


def test_mutations_by_operator_counts_each_mutation(tmp_path):
    cases1, intr1 = _negative_case("c1", "change_type", 422)
    cases2, intr2 = _negative_case("c2", "change_type", 422)
    cases3, intr3 = _negative_case("c3", "remove_required_property", 400)
    run = _analyze(tmp_path, "POST /widgets", {**cases1, **cases2, **cases3}, {**intr1, **intr2, **intr3})
    assert run.mutations.by_operator == {"change_type": 2, "remove_required_property": 1}


def test_mutations_by_location_uses_components(tmp_path):
    body_cases, body_intr = _negative_case("c1", "change_type", 422, location="body")
    query_cases, query_intr = _negative_case("c2", "change_type", 422, location="query")
    run = _analyze(tmp_path, "POST /w", {**body_cases, **query_cases}, {**body_intr, **query_intr})
    assert run.mutations.by_location == {"body": 1, "query": 1}


@pytest.mark.parametrize(
    ("status", "expected_count", "expected_rejected", "expected_accepted"),
    [
        (422, 1, 1, 0),  # 4xx: the server caught the negative mutation
        (200, 1, 0, 1),  # 2xx: wire-side negation, the finding to flag
        (500, 1, 0, 0),  # 5xx: counted, but neither accepted nor rejected
    ],
    ids=["rejected", "accepted", "server-error"],
)
def test_mutation_grid_outcome_attribution(tmp_path, status, expected_count, expected_rejected, expected_accepted):
    cases, intr = _negative_case("c1", "change_type", status, location="body")
    cell = _analyze(tmp_path, "POST /w", cases, intr).mutations.grid["body|change_type"]
    assert (cell.count, cell.rejected, cell.accepted) == (expected_count, expected_rejected, expected_accepted)


def test_mutation_grid_handles_multiple_mutations_per_case(tmp_path):
    extra = [{"operator": "value_violator", "channel": "value", "schema_pointer": "", "keywords": ["minimum"]}]
    cases, intr = _negative_case("c1", "change_type", 422, location="body", extra_mutations=extra)
    run = _analyze(tmp_path, "POST /w", cases, intr)
    assert run.mutations.by_operator == {"change_type": 1, "value_violator": 1}
    assert run.mutations.grid["body|change_type"].count == 1
    assert run.mutations.grid["body|value_violator"].count == 1


def test_mutation_location_mixed_when_multiple_components_negative(tmp_path):
    case = _case(ONE_MUTATION, components=("body", "query"))
    run = _analyze_one(tmp_path, case)
    assert run.mutations.by_location == {"mixed": 1}
    assert "mixed|change_type" in run.mutations.grid


def test_mutation_location_unknown_when_no_component_negative(tmp_path):
    case = _case(ONE_MUTATION, component_mode="positive")
    assert _analyze_one(tmp_path, case).mutations.by_location == {"unknown": 1}


def test_mutations_empty_when_no_mutation_data(tmp_path):
    case = _case({}, components=("path",), method="GET", mode="positive", phase="coverage")
    run = _analyze_one(tmp_path, case, label="GET /w", status=200)
    assert run.mutations.by_operator == {}
    assert run.mutations.by_location == {}
    assert run.mutations.grid == {}


def test_coverage_scenarios_count_per_kind(tmp_path):
    cases = {
        "c1": _case({"scenario": "value_above_maximum"}, phase="coverage"),
        "c2": _case({"scenario": "value_above_maximum"}, phase="coverage"),
        "c3": _case({"scenario": "missing_parameter"}, phase="coverage"),
    }
    interactions = {
        "c1": {"response": {"status_code": 422}},
        "c2": {"response": {"status_code": 200}},  # accepted: wire-side coercion
        "c3": {"response": {"status_code": 400}},
    }
    by_kind = _analyze(tmp_path, "POST /w", cases, interactions).coverage_scenarios.by_kind
    assert by_kind["value_above_maximum"].count == 2
    assert by_kind["value_above_maximum"].rejected == 1
    assert by_kind["value_above_maximum"].accepted == 1
    assert by_kind["missing_parameter"].count == 1
    assert by_kind["missing_parameter"].rejected == 1


def test_coverage_scenarios_only_collected_in_coverage_phase(tmp_path):
    case = _case({"scenario": "value_above_maximum"})
    assert _analyze_one(tmp_path, case).coverage_scenarios.by_kind == {}
