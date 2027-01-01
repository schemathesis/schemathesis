# Architecture

Schemathesis is a property-based API testing framework. It loads an API
description (OpenAPI, GraphQL, gRPC, or SOAP), discovers its *operations*,
generates requests against them, and checks the responses.

## A run

1. **Load.** A loader parses the schema and discovers its operations.
2. **Plan.** The engine picks a sequence of *phases* and runs them in order.
3. **Generate.** Each phase produces *cases*: concrete requests with positive
   (schema-conforming) or negative (constraint-violating) data.
4. **Send and check.** The engine sends each case and runs the configured
   *checks* against the response.
5. **Report.** The engine emits events that `st run`, `st fuzz`, and the report
   writers consume.

The pytest plugin runs the same generation, hook, and check machinery inside
pytest's own lifecycle. It has no phases and emits no engine events.

## Phases

| Phase | Generates |
|---|---|
| `setup` | No cases; probes server capabilities, raises schema-level warnings, signs up for credentials when the user supplied none (`[auth] auto-signup`), and loads dictionaries |
| `examples` | Cases from schema-supplied values |
| `coverage` | Cases that walk every constraint in the schema |
| `fuzzing` | Random, Hypothesis-driven cases |
| `stateful` | Multi-step scenarios driven as a state machine |
| `continuous_fuzzing` | Cases for `st fuzz`, which runs setup, this phase, and teardown |
| `teardown` | No cases; runs `teardown` hooks, when any exist, once testing ends, however the run stopped |

Setup and teardown are internal: they have no phase configuration. Examples,
coverage, fuzzing, and stateful each turn off with
`[phases.<name>] enabled = false`. The engine skips any phase the specification
does not support, and skips stateful when the schema has no transitions between
operations (e.g., OpenAPI links).

## Fuzzing under `--max-time`

With `--max-time`, fuzzing and stateful run in cycles (`engine/core.py`). Each
cycle gives both phases another turn, until the budget runs out or a cycle sends
no request. To decide which operations get those turns, the engine counts the
distinct *behaviors* of each operation: status codes, response structure,
failure messages, and the query parameters sent (`core/behaviors.py`). Each
source of behaviors keeps its own count; extensions add sources through
`context.add_behavior_source`. In the fuzzing phase:

- An operation's turn ends after 30 responses in a row with no new behavior
  (`engine/run/unit/_case.py`).
- An operation whose last two turns showed no new behavior sits out later
  cycles, returning every 2nd, then 4th, then 8th cycle, until a turn shows a
  new behavior (`engine/run/unit/__init__.py`).

## Transports

A configurable transport sends each case to the server: live HTTP via
`requests`, live gRPC via `grpcio`, or direct calls into a mounted WSGI or ASGI
application. The same case runs against any transport supported by its schema.

## Events

The engine emits one stream of events, defined in `engine/events.py`:
`EngineStarted`, `PhaseStarted`/`PhaseFinished`, `ScenarioStarted`/`ScenarioFinished`,
`NonFatalError`, `EngineFinished`, and others. Event handlers in `cli/` consume
that stream: terminal output and one handler per report format
(`cli/commands/run/handlers/`), wired in `cli/executor.py`. Handlers call the
format serializers in `reporting/`. Adding a report needs no engine change.

## Layers

Spec-specific logic lives in `specs/`. The engine, case generation, and hook
machinery reach it through `BaseSchema`, the abstract interface in `schemas.py`,
and stay spec-agnostic. `ApiSchema` in `core/spec.py` is the protocol that lists
what the engine uses. The coverage phase's JSON Schema constraint walker also
lives in `specs/` (`specs/openapi/coverage/`); the engine calls it through
methods on that interface.

Outside `specs/`, these import it at runtime: the public `openapi/`, `graphql/`,
`grpc/`, and `soap/` packages, `cli/`, `transport/grpc.py`, `registrations.py`,
which saves and restores the global registries, and `checks.py`, which imports
the OpenAPI checks so their `@schemathesis.check` decorators register them.

| Module | Responsibility |
|---|---|
| `core/` | Foundation: errors, JSON Schema utilities, primitive data types. Depends only on stdlib and third-party packages |
| `schemas.py` | `BaseSchema`, the abstract schema interface, and `APIOperation`, the operation type shared by every spec |
| `openapi/`, `graphql/`, `grpc/`, `soap/` | Public entry points for loading each supported API description |
| `specs/openapi/`, `specs/graphql/`, `specs/grpc/`, `specs/soap/` | Concrete schema implementations: parsing, spec-flavored generation, and spec-specific behavior |
| `generation/` | Produces cases |
| `hooks.py`, `hook_specs.py` | Hook dispatch, and the name and signature of every hook |
| `checks.py` | The `CHECKS` registry, the `@schemathesis.check` decorator, and the context passed to every check |
| `auths.py` | Custom authentication providers |
| `filters.py` | Operation filters (`include`/`exclude`) |
| `engine/` | The test runner described above. `core.py` builds the phase plan and skips unsupported phases; `run/` executes the phases |
| `transport/` | Sends a case over HTTP with `requests`, over gRPC with `grpcio`, or into a WSGI or ASGI app through the clients in `python/` |
| `cli/` | The `st` command line (`run`, `fuzz`, `replay`, `explain`) and the event handlers that write reports; JSON and Web Fuzzing Commons (WFC) reports live in `cli/json_report.py` and `cli/wfc_report.py` |
| `reporting/` | Serializers for HAR, VCR, JUnit, Allure, NDJSON, and HTML reports; crash files for `st replay` |
| `pytest/` | The pytest plugin |
| `config/` | Parses `schemathesis.toml`; `ReportFormat` lists the report formats |
| `baseline/` | The known-failure baseline file: load, match, save |
| `wfc/` | Web Fuzzing Commons authentication |
| `python/` | In-process ASGI, WSGI, and Django clients, plus the registry behind `@schemathesis.python.constants` |
