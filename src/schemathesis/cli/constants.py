from enum import IntEnum

MISSING_BASE_URL_MESSAGE = "The `--url` option is required when specifying a schema via a file."
MIN_WORKERS = 1
DEFAULT_WORKERS = MIN_WORKERS
MAX_WORKERS = 64
COLOR_OPTIONS_INVALID_USAGE_MESSAGE = "Can't use `--no-color` and `--force-color` simultaneously"
ISSUE_TRACKER_URL = (
    "https://github.com/schemathesis/schemathesis/issues/new?"
    "labels=Status%3A%20Needs%20Triage%2C+Type%3A+Bug&template=bug_report.md&title=%5BBUG%5D"
)
EXTENSIONS_DOCUMENTATION_URL = "https://schemathesis.readthedocs.io/en/stable/guides/extending/"
DISCORD_LINK = "https://discord.gg/R9ASRAmHnA"


class ExitCode(IntEnum):
    OK = 0
    # Checks failed or bugs were found.
    FAILURES = 1
    # The run could not do its job: configuration, schema or internal error, or nothing was tested.
    ERROR = 2
    # Ctrl-C stopped the run before it finished, following the shell's 128 + SIGINT convention.
    INTERRUPTED = 130


# Schemathesis 3 `run` options and what replaces them
REMOVED_RUN_OPTIONS = {
    "-A": "Remove it: '--auth' uses HTTP Basic authentication.",
    "--auth-type": "Remove it: '--auth' uses HTTP Basic authentication.",
    "--contrib-openapi-formats-uuid": "Schemathesis generates the 'uuid' format by default.",
    "--code-sample-style": "Code samples always use cURL.",
    "--debug-output-file": "It has no replacement.",
    "--dry-run": "It has no replacement.",
    "--experimental": "All experimental features are stable.",
    "--fixups": "It has no replacement.",
    "--force-schema-version": "It has no replacement.",
    "--hypothesis-deadline": "It has no replacement.",
    "--hypothesis-report-multiple-bugs": "It has no replacement.",
    "--hypothesis-verbosity": "It has no replacement.",
    "--show-trace": "Error reports always include stack traces.",
    "--validate-schema": "It has no replacement.",
    "--verbosity": "It has no replacement.",
    "-b": "Use '--url' instead.",
    "--base-url": "Use '--url' instead.",
    "--cassette-format": "Use '--report' instead.",
    "--cassette-preserve-exact-body-bytes": "Use '--report-preserve-bytes' instead.",
    "--contrib-openapi-fill-missing-examples": "Use the '[phases.examples]' configuration table instead.",
    "--contrib-unique-data": "Use '--generation-unique-inputs' instead.",
    "--data-generation-methods": "Use '--mode' instead.",
    "--endpoint": "Use '--include-path' or '--exclude-path' instead.",
    "--exitfirst": "Use '--max-failures=1' instead.",
    "--experimental-no-failfast": "Use '--continue-on-failure' instead.",
    "--hypothesis-database": "Use '--generation-database' instead.",
    "--hypothesis-derandomize": "Use '--generation-deterministic' instead.",
    "--hypothesis-max-examples": "Use '--max-examples' instead.",
    "--hypothesis-phases": "Use '--phases' instead: 'explicit' is 'examples', 'generate' is 'fuzzing'.",
    "--hypothesis-no-phases": "Use '--phases' instead: 'explicit' is 'examples', 'generate' is 'fuzzing'.",
    "--hypothesis-seed": "Use '--seed' instead.",
    "--hypothesis-suppress-health-check": "Use '--suppress-health-check' instead.",
    "--junit-xml": "Use '--report-junit-path' instead.",
    "--method": "Use '--include-method' or '--exclude-method' instead.",
    "--operation-id": "Use '--include-operation-id' or '--exclude-operation-id' instead.",
    "--pre-run": "Use the 'SCHEMATHESIS_HOOKS' environment variable instead.",
    "--request-proxy": "Use '--proxy' instead.",
    "--request-tls-verify": "Use '--tls-verify' instead.",
    "--sanitize-output": "Use '--output-sanitize' instead.",
    "--set-header": "Use '--header' instead.",
    "--set-cookie": "Use parameter overrides in the configuration file instead.",
    "--set-path": "Use parameter overrides in the configuration file instead.",
    "--set-query": "Use parameter overrides in the configuration file instead.",
    "--skip-deprecated-operations": "Use '--exclude-deprecated' instead.",
    "--stateful": "Stateful testing runs by default; '--phases' selects the phases to run.",
    "--store-network-log": "Use '--report-vcr-path' instead.",
    "--cassette-path": "Use '--report-vcr-path' instead.",
    "--tag": "Use '--include-tag' or '--exclude-tag' instead.",
    "--targets": "Use '--generation-maximize' instead.",
}
