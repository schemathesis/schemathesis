# Configuration Options

This page lists every `schemathesis.toml` option and how it is resolved at runtime. The settings are organized into two main categories:

- **Global**: These control CLI behavior, output formatting, and overall test execution. They are defined at the top level and affect the CLI invocation.
- **Project**: Settings under `[[project]]` customize a single API. If you place project settings at the top level (without `[[project]]`), they become defaults for all projects.

!!! tip "Editor autocompletion"
    Point your editor at the [JSON Schema for `schemathesis.toml`](../configuration.md#editor-support) to get inline validation and completions while you edit.

## Configuration Resolution

Schemathesis applies settings from highest to lowest precedence:

1. CLI options
2. Operation-specific phase settings
3. Operation settings (e.g., `[[operations]]`)
4. Global phase settings (e.g., `[phases.fuzzing]`)
5. Project settings (e.g., `[[project]]`)
6. Global settings

## Environment Variable Substitution

Schemathesis supports using environment variables in configuration files with the `${VAR_NAME}` syntax:

```toml
base-url = "https://${API_HOST}/v1"
headers = { Authorization = "Bearer ${API_TOKEN}" }
```

This allows you to maintain a single configuration file across different environments by changing environment variables rather than the configuration itself.

Only `${VAR_NAME}` is substituted. Every other `$` is kept as is, including `$VAR_NAME` and `$$`, so values like password hashes need no escaping. Write `$${` for a literal `${`:

```toml
# Sent as is
parameters = { "body.password" = "$argon2id$v=19$m=65536,t=2,p=1$c29tZXNhbHQ" }
# Sent as the literal `${USER_ID}`
headers = { "X-Template" = "$${USER_ID}" }
```

A variable that is not set is an error, and so is a `${` that does not form a valid placeholder, such as `${API_TOKEN` or `${api.token}`.

!!! note ""
    With `pytest`, variables are resolved when `SchemathesisConfig` is created (typically inside `schemathesis.openapi.from_url`).

## Operation-Specific Configuration

Schemathesis allows applying custom configuration to specific API operations in a few ways:

```toml
[[operations]]
# By exact path
include-path = "/users"
# By HTTP method
exclude-method = "POST"
# By full operation name
# include-name = "POST /users/"
# By OpenAPI tag
# include-tag = "admin"
# By OpenAPI operation ID
# include-operation-id = "delete-user"
enabled = false
```

!!! note "Applying filters"
    The config above will disable all operations matching the set of filters.

### Test One Operation

To test only `GET /users/`, disable every other operation. This block matches every operation except `GET /users/` and disables them:

```toml
[[operations]]
exclude-name = "GET /users/"
enabled = false
```

An operation block matches when an operation matches any `include-*` filter (or when the block has no include
filters) and none of its `exclude-*` filters. Across blocks, matches accumulate: an operation is disabled when it
matches any block with `enabled = false`.

Using `include-name = "GET /users/"` with `enabled = true` does not narrow the run: it enables the matching operation
but leaves every other operation enabled. For a one-off run, use the
[CLI operation filter](../tutorials/cli.md#confirming-the-fix).

## Parameter Overrides

Parameters can be overridden at the global or operation level:

```toml
# Global parameters
[parameters]
api_version = "v2"

# Operation-specific parameters
[[operations]]
include-name = "GET /users/"
parameters = { limit = 50, offset = 0 }

[[operations]]
include-name = "GET /users/{user_id}/"
# Disambiguate parameters with the same name
parameters = { "path.user_id" = 42, "query.user_id" = 100 }
```

## Fuzz Dictionaries

Curated value pools that Schemathesis samples during request generation. Define dictionaries once and enable them either by JSON Schema type or by named parameter.

```toml
[dictionaries.users]
values = [42, 100, 9999]

[dictionaries.edge]
values = ["admin", "root", "' OR 1=1--"]

# Sample from `edge` for every string parameter, 5% of the time
[generation.dictionaries]
string = { dictionary = "edge", probability = 0.05 }
integer = { dictionary = "users", probability = 0.1 }

# Target a specific parameter; defaults to probability = 1.0
[parameters]
"path.user_id" = { dictionary = "users" }
"query.q" = { dictionary = "edge", probability = 0.2 }
```

Load entries from a libFuzzer/AFL-format file via `from-file = "fuzz/edge.dict"` instead of `values = [...]`. Paths resolve relative to the config file directory; absolute paths are accepted.

Fill a dictionary from an API response via `from-operation = "GET /users"` with `pointer = "/data/*/id"`, a JSON Pointer into the response body where `*` matches each array item. Optional `parameters` set the request's parameters, keyed by `path.`, `query.`, `header.` or `cookie.` names, e.g. `parameters = { "query.limit" = 100 }`. A parameter set to `{ dictionary = "users" }` sends one request per value of that dictionary, up to 100 per dictionary. `st run` and `st fuzz` send the request before testing starts; see [Fuzz Dictionaries](../guides/fuzz-dictionary.md#fill-a-dictionary-from-the-api).

For GraphQL, name the field as `from-operation = "Query.users"` and give the query to send in `query`, e.g. `query = "{ users { id } }"` with `pointer = "/data/users/*/id"`. Keys in `parameters` are then the query's variables, e.g. `parameters = { team = { dictionary = "teams" } }` for `$team`.

For request bodies, target fields with a JSONPath subset ([RFC 9535](https://www.rfc-editor.org/rfc/rfc9535)) rooted at `body.`:

```toml
[dictionaries.card_numbers]
values = ["1234-5678-9012-3456", "4111-1111-1111-1111"]

[dictionaries.emails]
values = ["test@example.com", "admin@example.com"]

[parameters]
"body.ccNumber" = { dictionary = "card_numbers" }
"body.user.email" = { dictionary = "emails" }
"body.items[*].name" = { dictionary = "emails", probability = 0.4 }
```

Body keys support dotted names for object properties, `[*]` for "every array element", and `body.[*]` when the body itself is a top-level array. Quote names that contain a dot or brackets: `"body.'@odata.type'"`. Recursive descent (`body..x`), positional indices (`body.x[3]`), filters, and slices are not supported.

Query, header and cookie keys take `[*]` after the parameter name to fill every item of an array parameter, e.g. `"query.site_ids[*]" = { dictionary = "sites" }`.

Rules:

- `values`, `from-file` and `from-operation` are mutually exclusive; `values` accepts strings, integers, and finite numbers.
- `from-operation` requires `pointer`, plus `query` for GraphQL; `pointer`, `parameters` and `query` apply only to `from-operation` dictionaries.
- Type-wide bindings filter entries by the target type (`integer` keeps base-10 ints, `number` keeps finite numbers, `string` keeps everything); a dictionary with zero eligible entries for its bound type is a config error.
- `probability` is required for type-wide bindings (greater than 0, at most 1) and optional for parameter bindings (defaults to `1.0`).
- Parameter bindings win over type-wide; operation-scoped wins over global. Scalar parameter overrides still force the exact value.

## Global Settings

#### `color`

!!! note ""

    **Type**: `Boolean or None`  
    **Default**: `null`  

    Use color in CLI output. Schemathesis auto-detects color support by default. Set `true` to force color, `false` to disable.

    ```toml
    color = false
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command.

#### `suppress-health-check`

!!! note ""

    **Type**: `Array[String]`  
    **Default**: `[]`  

    Specifies a list of health checks to disable during test execution. Possible values include: `data_too_large`, `filter_too_much`, `too_slow`, `large_base_example`, and `all`.

    ```toml
    suppress-health-check = ["too_slow", "data_too_large"]
    ```

#### `seed`

!!! note ""

    **Type:** `Integer`  
    **Default:** `null`  

    Random seed for reproducible test runs. Setting the same seed value will result in the same sequence of generated test cases.

    ```toml
    seed = 42
    ```

#### `max-failures`

!!! note ""

    **Type**: `Integer (≥1)`  
    **Default**: `null`  

    Terminates the test run after the specified number of failures is reached.

    ```toml
    max-failures = 42
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command. For pytest, use pytest's own `-x` or `--maxfail` options instead.

#### `max-time`

!!! note ""

    **Type**: `Integer (≥1)`  
    **Default**: `null`  

    Time budget for the whole run, in seconds. Each phase gets a share of it, then fuzzing and
    stateful testing repeat with fresh data until the budget is spent.

    Applies to both `st run` and `st fuzz`. To bound only `st fuzz`, use [`fuzz.max-time`](#fuzzmax-time),
    which takes precedence over this key.

    ```toml
    max-time = 600
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command. For pytest, use pytest's own `--timeout` plugin or your CI job timeout instead.

#### `warnings`

!!! note ""

    **Type**: `Boolean`, `Array[String]`, or `Object`
    **Default**: `true` (all warnings enabled)

    Warnings flag conditions that may keep tests from exercising core logic.

    **Simple formats:**

    ```toml
    # Disable all warnings
    warnings = false
    ```

    ```toml
    # Enable specific warnings only
    warnings = ["missing_auth", "validation_mismatch"]
    ```

    **Object format** (for advanced control):

    ```toml
    [warnings]
    # Control which warnings to display
    display = ["missing_auth", "missing_test_data", "validation_mismatch", "state_conflict"]

    # Make specific warnings cause test failure (exit code 1)
    fail-on = ["validation_mismatch"]
    ```

    ```toml
    [warnings]
    # Fail on all displayed warnings (exit code 1)
    fail-on = true
    ```

    When `fail-on` is configured, Schemathesis will exit with code 1 if any of the specified warnings are encountered, even if all checks pass. This is useful for CI/CD pipelines that should fail when configuration or test data issues are detected.

    `warnings` also works in `[[operations]]`, in any of the formats above. Silence warnings for a single operation:

    ```toml
    [[operations]]
    include-name = "GET /orders/{order_id}"
    warnings = false
    ```

    Available warnings (see the [Warnings reference](warnings.md) for details):

    - `missing_auth`: API returns only 401/403 responses, suggesting missing or invalid authentication
    - `base_url_mismatch`: every response is 404 and `--url` omits the path declared in the schema
    - `missing_test_data`: API returns mostly 404 or 410 responses, suggesting test data doesn't match existing resources
    - `validation_mismatch`: API rejects most generated data with 4xx errors, suggesting schema/validation mismatch
    - `missing_deserializer`: Response has structured schema but no registered deserializer for validation
    - `unused_openapi_auth`: Configured OpenAPI auth scheme is not defined in the schema
    - `unsupported_regex`: A `pattern` in the schema cannot be used to generate values
    - `method_not_allowed`: Operation consistently returned `405 Method Not Allowed`; subsequent phases skip it
    - `constants_extraction`: A source registered with `@schemathesis.python.constants` produced nothing usable
    - `unmatched_filter`: A filter expression matched no API operation
    - `unresolvable_reference`: A parameter or response schema names a component that does not exist
    - `rate_limited`: Most requests to an operation returned 429 Too Many Requests
    - `dictionary_mismatch`: Most entries of a dictionary fail the schema of the parameter they are bound to
    - `timeout_units`: `request-timeout` or `max_response_time` is 1000 seconds or more, likely given in milliseconds
    - `unsupported_field`: A gRPC or SOAP request message has a field Schemathesis does not generate
    - `not_served`: Every request to an operation returned a status saying the server does not serve it
    - `state_conflict`: An operation never succeeded and mostly returned conflicts, like `409`
    - `low_valid_rate`: An operation accepted only a small share of the requests sent to it (opt-in; enable it by name)

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command. The pytest plugin uses pytest's own warning system.

### Reporting

#### `reports.directory`

!!! note ""

    **Type**: `String`  
    **Default**: `"schemathesis-report"`  

    Specifies the directory where all test reports are stored.

    ```toml
    [reports]
    directory = "test-results"
    ```

#### `reports.preserve-bytes`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `false`  

    Retains the exact byte sequences of payloads in reports, encoded as base64 when enabled.

    ```toml
    [reports]
    preserve-bytes = true
    ```

#### `reports.<format>.enabled`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `false`  

    Enables the generation of the specified report format. Replace `<format>` with one of: `junit`, `vcr`, `har`, `ndjson`, `json`, `wfc`, `pytest`, `gitlab`, `allure`, or `html`. `ndjson`, `json`, `wfc` and `pytest` are CLI-only.

    ```toml
    [reports.junit]
    enabled = true
    ```

#### `reports.<format>.path`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Specifies a custom path for the report of the specified format. Replace `<format>` with one of: `junit`, `vcr`, `har`, `ndjson`, `json`, `wfc`, `pytest`, `gitlab`, `allure`, or `html`. For `allure` and `html`, this is a directory path.

    Setting this path automatically enables report generation without requiring `enabled = true`.

    ```toml
    [reports.junit]
    path = "./test-reports/schemathesis-results.xml"
    ```

### Output

!!! warning "Sanitization is key-based, and does not cover all bodies"

    Values are replaced when their **key** matches `keys-to-sanitize` or contains a marker from
    `sensitive-markers`. That covers request and response headers, query parameters, URL credentials,
    and the reproduction command.

    In `Cookie` and `Set-Cookie` headers, each cookie name is a key: `Cookie: sessionid=abc; lang=en` becomes
    `Cookie: sessionid=[Filtered]; lang=en`. A cookie header that is not `name=value` pairs is replaced whole.

    The names of the schema's `apiKey` security schemes are keys too, in addition to `keys-to-sanitize`: an API key
    sent as the `jwt` cookie or the `X-Access` header is masked.

    **Request bodies are masked only in some outputs.** Terminal output, crash files and the JUnit, Allure and HTML
    reports mask their fields. VCR, HAR, NDJSON, GitLab and pytest reports store request bodies as they were sent.

    **Response bodies are written verbatim** — to the terminal and to every report format. A secret the
    API returns in a body is not redacted, whatever its key is named. Treat failure output and report
    artifacts as sensitive.

#### `output.sanitization.enabled`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Controls automatic sanitization of output data to obscure sensitive information.

    ```toml
    [output.sanitization]
    enabled = false
    ```

#### `output.sanitization.keys-to-sanitize`

!!! note ""

    **Type**: `List[String]`  
    **Default**: List of common sensitive keys (auth tokens, passwords, etc.)  

    Specific keys that will be automatically sanitized in output data.

    ```toml
    [output.sanitization]
    keys-to-sanitize = ["password", "token", "auth"]
    ```

#### `output.sanitization.sensitive-markers`

!!! note ""

    **Type**: `List[String]`  
    **Default**: `["token", "key", "secret", "password", "auth", "session", "passwd", "credential"]`  

    Substrings that indicate a key might contain sensitive information requiring sanitization.

    ```toml
    [output.sanitization]
    sensitive-markers = ["secret", "auth", "key"]
    ```

#### `output.sanitization.replacement`

!!! note ""

    **Type**: `String`  
    **Default**: `"[Filtered]"`  

    The text used to replace sensitive data in output.

    ```toml
    [output.sanitization]
    replacement = "***REDACTED***"
    ```

#### `output.truncation.enabled`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Controls whether large output data should be truncated.

    ```toml
    [output.truncation]
    enabled = false
    ```

#### `output.truncation.max-payload-size`

!!! note ""

    **Type**: `Integer`  
    **Default**: `512`  

    Maximum size in bytes for payloads before truncation occurs.

    ```toml
    [output.truncation]
    max-payload-size = 1024
    ```

#### `output.truncation.max-lines`

!!! note ""

    **Type**: `Integer`  
    **Default**: `10`  

    Maximum number of lines to display for multi-line output.

    ```toml
    [output.truncation]
    max-lines = 20
    ```

#### `output.truncation.max-width`

!!! note ""

    **Type**: `Integer`  
    **Default**: `80`  

    Maximum width in characters for each line before horizontal truncation.

    ```toml
    [output.truncation]
    max-width = 100
    ```

#### `output.truncation.max-recorded-payload-size`

!!! note ""

    **Type**: `Integer`  
    **Default**: `1048576`  

    Maximum size in bytes of a response body kept in reports. A larger body is recorded as a prefix, and the report
    contains the size the server sent. Checks always run against the whole body. Set to `0` to record bodies in full.

    ```toml
    [output.truncation]
    max-recorded-payload-size = 65536
    ```

### Cache

Schemathesis caches discoveries that survive across runs — error-feedback observations parsed from 4xx bodies, operations that require authentication beyond what the spec declares, and operations that consistently return `405 Method Not Allowed`. On startup the cache is replayed during the setup phase so subsequent phases skip rediscovery.

The cache lives at `.schemathesis/<project-slug>/cache/` in the working directory by default. The directory is created on first write; consider adding it to `.gitignore`. The cache is advisory — any read/write failure degrades to a no-op for the run.

Sensitive headers, cookies, and body fields are stripped before persistence, following the same `output.sanitization` rules used elsewhere.

!!! info "CLI Only"
    `schemathesis run` uses both keys for this cache and for [crash files](../guides/crash-reproduction.md). `schemathesis fuzz` uses them only for crash files; it neither replays nor writes this cache. `schemathesis replay` looks for crash files in `cache.directory`.

#### `cache.enabled`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Whether Schemathesis writes and replays the per-project cache.

    ```toml
    [cache]
    enabled = false
    ```

#### `cache.directory`

!!! note ""

    **Type**: `String or null`  
    **Default**: `null` (resolves to `.schemathesis/<project-slug>/cache/`)  

    Override the cache location. Useful for CI workflows that share cache across builds via an artifact mount.

    ```toml
    [cache]
    directory = "/var/cache/schemathesis"
    ```

## Project Settings

These settings can only be applied at the project level.

#### `base-url`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    Sets the base URL for the API under test. This setting is required when testing with a file-based schema.

    ```toml
    # Optionally under a named project
    # [[project]]
    base-url = "https://api.example.com"
    ```

#### `origin`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    Sets the API origin - scheme, host and port only. The base path comes from the schema's `basePath` or `servers[0].url`. Cannot be combined with `base-url` in the same project; `--url` and `--origin` on the command line take precedence over both.

    ```toml
    # Optionally under a named project
    # [[project]]
    origin = "http://127.0.0.1:8080"
    ```

#### `servers.variables`

!!! note ""

    **Type:** `Object (string values)`  
    **Default:** `{}`  

    Overrides server variable defaults declared in OpenAPI `servers[].url` templates. Use this to retarget environments without `--url`.

    ```toml
    [servers.variables]
    hostname = "staging.example.com"
    version = "v2"
    ```

    Given a schema with `servers[0].url = "https://{hostname}/{version}"`, requests will target `https://staging.example.com/v2/...` instead of the spec defaults.

#### `hooks`

!!! note ""

    **Type:** `String or Array of Strings`  
    **Default:** `null`  

    Python modules with custom hooks and [extensions](hooks.md#extensions), as module names or file paths, loaded in order. Use them to define custom checks, adjust data generation, or extend CLI.

    ```toml
    # Global hooks for all projects
    hooks = ["myproject.tests.hooks", "status_log"]
    
    # Or project-specific hooks
    # [[project]]
    # hooks = "myproject.payments.hooks"
    ```

#### `extensions`

!!! note ""

    **Type:** `Table of Tables`  
    **Default:** `{}`  

    Settings for [extensions](hooks.md#extensions), one table per extension name. `st run` and `st fuzz` pass each table to its extension at startup and stop if a table matches no loaded extension. String values support [environment variables](#environment-variable-substitution). Allowed only at the top level, not in `[[project]]`.

    ```toml
    [extensions.status-log]
    label = "${ENVIRONMENT}"
    ```

#### `workers`

!!! note ""

    **Type:** `Integer or "auto"`  
    **Default:** `1`  

    Specifies the number of concurrent workers for running unit test phases.

    ```toml
    workers = 4       # Use exactly 4 workers
    ```

    ```toml
    workers = "auto"  # Allocate workers based on the number of available CPU cores
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command. For parallel execution with pytest, use `pytest-xdist`.

#### `wait-for-schema`

!!! note ""

    **Type:** `Number (≥1.0)`  
    **Default:** `null`  

    Maximum duration, in seconds, to wait for the API schema to become available. Useful when testing services that take time to start up.

    ```toml
    wait-for-schema = 5.0
    ```

#### `app`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    Python ASGI or WSGI application to test in the same process, as `module:attribute`. `st run` and `st fuzz` then take the path the application serves its schema at, or an Open API file, as the schema location.

    ```toml
    app = "project.asgi:app"
    ```

#### `continue-on-failure`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `false`  

    When enabled, continues executing all test cases within a scenario, even after encountering failures.

    ```toml
    continue-on-failure = true
    ```

!!! info "CLI Only"
    This option applies to the `schemathesis run` and `schemathesis fuzz` commands.

#### `baseline`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    Path to the file recording the failures you have accepted, so a run reports them without failing. Equivalent to [`--baseline`](cli.md#-baseline-path), which also documents the flags that rewrite the file. See the [Baseline guide](../guides/baseline.md).

    ```toml
    # Optionally under a named project
    # [[project]]
    baseline = "schemathesis-baseline.json"
    ```

!!! info "CLI Only"
    This option applies to the `schemathesis run` and `schemathesis fuzz` commands.

### Phases

#### `phases.enabled`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Enables or disables all testing phases globally. When set to `false`, no phases will be executed during testing. This is commonly used to disable all phases first, then selectively enable specific ones.

    Run only the coverage phase:

    ```toml
    [phases]
    enabled = false
    coverage.enabled = true
    ```

#### `phases.<phase>.enabled`

!!! note "" 

    **Type**: `Boolean`  
    **Default**: `true`  

    Enables a testing phase. Replace `<phase>` with one of: `examples`, `coverage`, `fuzzing`, or `stateful`.

    ```toml
    [phases.coverage]
    enabled = false
    ```

#### `phases.<phase>.operation-ordering`

!!! note ""

    **Type**: `String`  
    **Default**: `"auto"`  

    Controls the execution order of API operations during testing phases.

    Possible values:

    - `"auto"`: Attempt dependency-based ordering using OpenAPI links and resource analysis, falling back to RESTful heuristics (POST/PUT -> GET/PATCH -> DELETE)
    - `"none"`: Execute operations in schema iteration order without reordering

    Dependency-based ordering ensures operations that create resources run before operations that read them, increasing the likelihood that later tests interact with already-created resources rather than empty storage.

    ```toml
    [phases.fuzzing]
    operation-ordering = "none"
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command for non-stateful phases (examples, coverage, fuzzing). The pytest plugin uses its own test execution model via `@schema.parametrize()`.

#### `phases.<phase>.extra-data-sources`

!!! note ""

    **Type**: `Object`  
    **Default**: `{ responses = true }`  

    Configure extra data sources to augment test generation. When enabled, Schemathesis uses data from previous API responses in addition to randomly generated values, producing test cases more likely to be accepted by the API.

    ```toml
    [phases.fuzzing.extra-data-sources]
    responses = false  # Disable using response data
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command.

    **Available sources:**

    - `responses` (boolean, default: `true`): Use values from successful API responses for test generation

#### `phases.examples.fill-missing`

!!! note "" 

    **Type**: `Boolean`  
    **Default**: `false`  

    Enable example generation for API operations with no explicit schema examples. Schema `default` values and captured response data (e.g., an ID returned by `POST /items`) are used instead of random generation.

    ```toml
    [phases.examples]
    fill-missing = true
    ```

#### `phases.coverage.generate-duplicate-query-parameters`

!!! note "" 

    **Type**: `Boolean`  
    **Default**: `false`  

    When enabled, the coverage phase will emit duplicate query parameters in test requests.
    For example: `GET /items?page_num=1&page_num=2`

    ```toml
    [phases.coverage]
    generate-duplicate-query-parameters = true
    ```

The negative coverage phase also sends `Content-Type: multipart/form-data` without a boundary for every operation. For operations with a request body, it sends one additional request with an undeclared media type. Only server errors from these probes are reported.

#### `phases.coverage.unexpected-methods`

!!! note "" 

    **Type**: `Array[String]`  
    **Default**: `["get", "put", "post", "delete", "options", "patch", "trace", "query"]`  

    Lists the HTTP methods to use when generating test cases with methods not specified in the API during the **coverage** phase.
    Schemathesis will limit negative testing of unexpected methods to those in the array; if omitted, all HTTP methods not specified in the spec are applied.
    Set to an empty array to disable unsupported method testing entirely.

    Responses to these requests are validated by the [`unsupported_method`](checks.md#unsupported_method) check, and the `OPTIONS` response additionally by [`allow_header_conformance`](checks.md#allow_header_conformance).

    Narrow this list when unsupported-method probes produce noise you do not intend to act on — see [Triaging Failures](../guides/triage.md).

    ```toml
    [phases.coverage]
    # Only test PATCH as an unsupported method
    unexpected-methods = ["PATCH"]

    # Disable unsupported method testing entirely
    # unexpected-methods = []
    ```

#### `phases.fuzzing.error-feedback.enabled`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Derive schema constraints from rejected requests. The setting sits under `fuzzing` but covers the whole run: examples, coverage, fuzzing, and stateful phases. When the API rejects a positive-mode request with a recognized 4xx validation envelope, Schemathesis applies the reported rules (required fields, formats, bounds, enums, patterns) to the operation's schema so later test cases are more likely to be accepted. See [Adaptive Testing](../explanations/adaptive-testing.md).

    ```toml
    [phases.fuzzing.error-feedback]
    enabled = false
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command.

#### `phases.stateful.max-steps`

!!! note ""

    **Type**: `Integer (≥2)`  
    **Default**: `6`  

    Specifies the maximum number of stateful steps (i.e., transitions between states) to perform in the **stateful** phase. Schemathesis stops exploring new state transitions once this limit is reached, even if additional valid transitions are available.

    ```toml
    [phases.stateful]
    max-steps = 50
    ```

#### `phases.stateful.inference.algorithms`

!!! note ""

    **Type**: `Array[String]`  
    **Default**: `["location-headers", "dependency-analysis"]`  

    Specifies which inference algorithms to use during the **stateful** phase. Schemathesis will use the specified algorithms to automatically analyze API responses and generate OpenAPI links for stateful testing.

    Available algorithms:

    - `location-headers` - Analyzes URLs in `Location` headers and response bodies to infer parameter extraction rules between operations.  
    - `dependency-analysis` - Analyzes your OpenAPI schema to detect resource dependencies between operations.  

    Set to an empty array to disable automatic link inference entirely.

    ```toml
    # Disable all inference
    [phases.stateful.inference]
    algorithms = []
    ```

#### `phases.stateful.link-calibration`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Adapts how often Schemathesis reuses link-extracted values for child operations during the **stateful** phase. When a link's extracted values keep producing 4xx responses, the engine generates fresh values for those parameters instead. Link selection is unaffected.

    ```toml
    [phases.stateful]
    link-calibration = false
    ```

#### `phases.<phase>.checks`

!!! note "" 

    **Type**: `Object`  
    **Default**: `{}`  

    Phase-specific overrides for checks.

    ```toml
    [phases.coverage.checks]
    not_a_server_error.enabled = false
    ```

### Authentication

#### `auth.basic`

!!! note ""

    **Type:** `Object`  
    **Default:** `null`  

    Provides basic authentication credentials. Define this object with `username` and `password` keys. This setting corresponds to the `--auth` CLI option.

    ```toml
    [auth]
    basic = { username = "${USERNAME}", password = "${PASSWORD}" }
    ```

#### `auth.openapi.<scheme>`

!!! note ""

    **Type:** `Object`
    **Default:** `null`

    OpenAPI-aware authentication that aligns with schema security definitions. Each `<scheme>` name must match a `securityScheme` from your OpenAPI spec. Schemathesis reads parameter names and locations from the schema.

    **API Key authentication:**

    ```toml
    [auth.openapi.ApiKeyAuth]
    api_key = "${API_KEY}"
    ```

    **HTTP Bearer authentication:**

    ```toml
    [auth.openapi.BearerAuth]
    bearer = "${TOKEN}"
    ```

    **HTTP Basic authentication:**

    ```toml
    [auth.openapi.BasicAuth]
    username = "${USERNAME}"
    password = "${PASSWORD}"
    ```

    Required fields by type:

    - API Key: `api_key`
    - HTTP Basic: `username`, `password`
    - HTTP Bearer: `bearer`

    Supported for OpenAPI 2.0 and 3.x schemas.

    !!! note
        CLI flags (`--auth`, `--header`) always take precedence over OpenAPI config. You cannot mix `[auth.basic]` and `[auth.openapi.*]` in the same config file.

#### `auth.dynamic.openapi.<scheme>`

!!! note ""

    **Type:** `Object`  
    **Default:** `null`  

    Fetches an authentication token from an endpoint at test time and applies it to requests matching `<scheme>`. The `<scheme>` name must match a `securityScheme` from your OpenAPI spec. Schemathesis reads the parameter name and location from the schema's security definition. The token is cached for the test run.

    **HTTP Bearer - token from response body:**

    ```toml
    [auth.dynamic.openapi.BearerAuth]
    path = "/auth/token"
    extract_selector = "/access_token"
    ```

    **HTTP Bearer - with credentials in the request payload:**

    ```toml
    [auth.dynamic.openapi.BearerAuth]
    path = "/auth/token"
    payload = { username = "${USERNAME}", password = "${PASSWORD}" }
    extract_selector = "/access_token"
    ```

    **HTTP Bearer - OAuth 2.0 password grant (form-encoded body):**

    ```toml
    [auth.dynamic.openapi.BearerAuth]
    path = "/auth/token"
    payload = { grant_type = "password", username = "${USERNAME}", password = "${PASSWORD}" }
    payload_content_type = "application/x-www-form-urlencoded"
    extract_selector = "/access_token"
    ```

    **HTTP Bearer - token from a response header:**

    ```toml
    [auth.dynamic.openapi.BearerAuth]
    path = "/auth/token"
    extract_from = "header"
    extract_selector = "X-Auth-Token"
    ```

    **Session cookie - form login responding with `Set-Cookie`:**

    ```toml
    [auth.dynamic.openapi.SessionCookie]
    path = "/login"
    payload = { username = "${USERNAME}", password = "${PASSWORD}" }
    payload_content_type = "application/x-www-form-urlencoded"
    extract_from = "cookie"
    extract_selector = "SESSION"
    ```

    **API Key:**

    ```toml
    [auth.dynamic.openapi.ApiKeyAuth]
    path = "/auth/token"
    extract_selector = "/access_token"
    ```

    | Field | Default | Description |
    |-------|---------|-------------|
    | `path` | required | Path on the API host, must start with `/` |
    | `method` | `"post"` | HTTP method for the token fetch request |
    | `payload` | none (no body) | Body sent with the fetch request; supports `${ENV_VAR}` substitution |
    | `payload_content_type` | `"application/json"` | Media type for the payload. Accepts `application/json` (and any `+json` variant, optionally with parameters such as `; charset=utf-8`) or `application/x-www-form-urlencoded` |
    | `extract_from` | `"body"` | Source of the token: `"body"`, `"header"` or `"cookie"` |
    | `extract_selector` | required | [JSON Pointer](https://www.rfc-editor.org/rfc/rfc6901) when `extract_from = "body"`, header name when `extract_from = "header"`, or cookie name when `extract_from = "cookie"` |
    | `retry_on` | `[401]` | Status codes that trigger a token refresh and a single request replay. `[]` disables reactive refresh for this scheme. |

    Supported for `http/bearer`, `apiKey`, and `oauth2` scheme types in OpenAPI 2.0 and 3.x. `oauth2` tokens are applied as `Authorization: Bearer <token>`.

    !!! note
        `auth.dynamic.openapi.*` and `auth.openapi.*` schemes cannot share the same name in the same config.

    !!! note
        When a response's status is in `retry_on`, Schemathesis replays the request with a fresh token. If the token fetch fails, the run ends with a "credentials likely invalidated" warning, and after 3 failed fetches in a row further token refreshes are disabled for the rest of the run. If the replay with a newly fetched token still returns a `retry_on` status, the status is not about the token: Schemathesis stops refreshing tokens for that operation's responses.

    !!! note
        Reactive refresh applies to every phase of `schemathesis run`, to `schemathesis fuzz`, to `case.call_and_validate()` (the pytest plugin) and to state machines from `schema.as_state_machine()`. A raw `case.call()` does not replay, since it performs no validation.

    !!! note
        Reactive refresh covers tokens from dynamic schemes and from `@schemathesis.auth(retry_on=...)` / `schema.auth(retry_on=...)` registrations. `retry_on` codes are pooled across every configured scheme, and a triggering status refreshes all cached tokens.

#### `auth.wfc`

!!! note ""

    **Type:** `Object`  
    **Default:** `null`  

    Authenticate using a [Web Fuzzing Commons](https://github.com/WebFuzzing/Commons) auth file. Schemathesis reads the login definitions from the file and applies the resulting credentials to every request.

    ```toml
    [auth.wfc]
    path = "./market-auth.yaml"
    peers = ["alice", "bob"]
    ```

    | Field | Default | Description |
    |-------|---------|-------------|
    | `path` | required | Path to a WFC authentication file (`.json`, `.yaml`, or `.yml`) |
    | `user` | `null` | Name of the auth entry to use. When omitted and the file lists more than one entry, Schemathesis tries each entry in document order per operation, moving on from the ones an operation rejects with `403` |
    | `refresh_interval` | `300` | Seconds to cache login credentials before re-authenticating |
    | `peers` | `null` | At least two users whose objects must stay private to each other; enables the [`object_level_authorization`](checks.md#object_level_authorization) check |

    Corresponds to the `--auth-wfc` and `--auth-wfc-user` CLI options.

    !!! note
        `[auth.wfc]`, `[auth.basic]`, and `[auth.openapi.*]` / `[auth.dynamic.openapi.*]` are mutually exclusive — configuring more than one is an error.

#### `auth.ws_security`

!!! note ""

    **Type:** `Object`  
    **Default:** `null`  

    WS-Security login (`UsernameToken`) for [SOAP services](../guides/soap.md#authentication). Can be combined with the other authentication settings and set for single operations.

    ```toml
    [auth.ws_security]
    username = "${USERNAME}"
    password = "${PASSWORD}"
    password_type = "digest"
    ```

    | Field | Default | Description |
    |-------|---------|-------------|
    | `username` | required | Name of the user |
    | `password` | required | Password of the user |
    | `password_type` | `"text"` | `"text"` sends the password as is, `"digest"` sends its digest |

#### `auth.auto-signup`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Sign up and log in through the sign-up and login operations the schema declares. See [Automatic Sign-Up](../guides/auth.md#automatic-sign-up).

    ```toml
    [auth]
    auto-signup = false
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command.

### Checks

#### `checks.enabled`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Enables or disables all checks globally. When set to `false`, no checks will be executed during testing. This is commonly used to disable all checks first, then selectively enable specific ones.

    Disable all checks except response schema validation:

    ```toml
    [checks]
    enabled = false
    response_schema_conformance.enabled = true
    ```

#### `checks.<check>.enabled`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Enables or disables the specified check. Replace `<check>` with one of the following:

      - `not_a_server_error`
      - `status_code_conformance`
      - `content_type_conformance`
      - `response_schema_conformance`
      - `response_headers_conformance`
      - `positive_data_acceptance`
      - `negative_data_rejection`
      - `use_after_free`
      - `ensure_resource_availability`
      - `missing_required_header`
      - `ignored_auth`
      - `object_level_authorization`
      - `unsupported_method`
      - `allow_header_conformance`

    ```toml
    [checks]
    response_schema_conformance.enabled = false
    ```

#### `checks.response_schema_conformance.validate-formats`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Validates `format` keywords (`date-time`, `uuid`, `email`, ...) while checking a response against its schema. Set to `false` to accept values that match the schema type but not its declared format — for example a `date-time` field returning `2018-03-26 14:43:59+00:00` (a space instead of the RFC 3339 `T`).

    Turn this off when format violations dominate your first run and you want to see the structural failures underneath — see [Triaging Failures](../guides/triage.md).

    ```toml
    [checks]
    response_schema_conformance.validate-formats = false
    ```

#### `checks.<check>.expected-statuses`

!!! note ""

    **Type:** `Array[Integer | String]`  
    **Default:** Depends on check:

      - `not_a_server_error`: `["2xx", "3xx", "4xx"]`
      - `positive_data_acceptance`: `["2xx", "3xx", "401", "403", "404", "409", "410", "429", "5xx"]`
      - `negative_data_rejection`: `["400", "401", "403", "404", "405", "406", "409", "410", "414", "415", "422", "428", "429", "5xx"]`
      - `missing_required_header`: `["400", "401", "403", "406", "415", "422"]`

    Defines the HTTP status codes expected from the API for specific checks. Different checks may interpret this setting differently:

      - For `positive_data_acceptance`: Defines status codes that indicate the API has accepted valid data
      - For `negative_data_rejection`: Defines status codes that indicate the API has properly rejected invalid data
      - For `missing_required_header`: Defines status codes that indicate the API has properly rejected a call without required header
      - For `not_a_server_error`: Defines status codes that are not considered server errors within the 5xx range

    This allows you to customize validation for APIs that use non-standard success or error codes.

    For Open API targets, status codes can be specified as exact integers (e.g., `200`) or as wildcard strings using the `X` character to match any digit (e.g., `"2XX"` to match all 2xx codes, `"4XX"` for all client error responses). For gRPC targets, gRPC status names such as `UNAVAILABLE` and `INTERNAL` are also accepted.

    ```toml
    [checks]
    positive_data_acceptance.expected-statuses = [200, 201, 202]
    ```

#### `checks.max_response_time`

!!! note ""

    **Type:** `Float (>0)`  
    **Default:** `null`  

    Maximum allowed API response time in seconds. Responses exceeding this limit will be reported as failures.

    ```toml
    [checks]
    max_response_time = 2.0
    ```

### Network

The following settings control how Schemathesis makes network requests to the API under test.

#### `headers`

!!! note ""

    **Type:** `Object`  
    **Default:** `{}`  

    Add custom HTTP headers to all API requests. Headers are specified as key-value pairs.

    Add a single header:

    ```toml
    headers = { "X-API-Key" = "${API_KEY}" }
    ```

    Add multiple headers:

    ```toml
    headers = { "X-API-Key" = "${API_KEY}", "Accept-Language" = "en-US" }
    ```

#### `proxy`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    Set the proxy URL for all network requests. Supports HTTP and HTTPS proxies.

    HTTP proxy:

    ```toml
    proxy = "http://localhost:8080"
    ```

    HTTPS proxy with authentication:

    ```toml
    proxy = "https://${USERNAME}:${PASSWORD}@proxy.example.com:8443"
    ```

#### `tls-verify`

!!! note ""

    **Type:** `String | Boolean`  
    **Default:** `true`  

    Control TLS certificate verification. Can be a boolean or a path to a CA bundle file.

    Disable TLS verification:

    ```toml
    tls-verify = false
    ```

    Use a custom CA bundle:

    ```toml
    tls-verify = "/path/to/ca-bundle.pem"
    ```

#### `rate-limit`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    Specify a rate limit for test requests in '<limit>/<duration>' format. Supports 's' (seconds), 'm' (minutes), and 'h' (hours) as duration units.

    100 requests per minute:

    ```toml
    rate-limit = "100/m"
    ```

    5 requests per second:

    ```toml
    rate-limit = "5/s"
    ```

    1000 requests per hour:

    ```toml
    rate-limit = "1000/h"
    ```

    Follow the API's own limits - no throttling until a `429`, then wait for the duration in its `Retry-After` header:

    ```toml
    rate-limit = "auto"
    ```

!!! info "CLI Only"
    `auto` applies to the `schemathesis run` and `schemathesis fuzz` commands; pytest does not retry a `429`. Fixed limits apply everywhere.

#### `max-redirects`

!!! note ""

    **Type:** `Integer`  
    **Default:** `30`  

    Maximum number of redirects to follow for each network request during tests.

    Redirects are followed only within the host of the redirected request. A redirect to another hostname, port, or
    scheme is not followed: the 3xx response is the test case's response and goes through checks as usual.

    Allow up to 5 redirects:

    ```toml
    max-redirects = 5
    ```

    Disable redirect following entirely and check the 3xx response itself:

    ```toml
    max-redirects = 0
    ```

#### `max-stream-events`

!!! note ""

    **Type:** `Integer`  
    **Default:** `20`  

    Maximum number of events to read from a Server-Sent Events (`text/event-stream`) response. Schemathesis stops reading once this many events have arrived, or the request timeout passes, and validates the events it received. Comments and blocks without `data` do not count.

    Read up to 100 events from a single operation's stream:

    ```toml
    [[operations]]
    include-path = "/events"
    max-stream-events = 100
    ```

#### `request-timeout`

!!! note ""

    **Type:** `Float`
    **Default:** `10.0`

    Set a timeout limit in seconds for each network request during tests. This is the maximum time to wait for a response before aborting the request. Must be a positive number. When omitted from configuration, defaults to 10 seconds.

    5 second timeout:

    ```toml
    request-timeout = 5.0
    ```

    500 millisecond timeout:

    ```toml
    request-timeout = 0.5
    ```

#### `request-retries`

!!! note ""

    **Type:** `Integer` or `{ max-attempts = N }`  
    **Default:** `0`  

    Number of times to retry a request on network-level failures (connection errors, timeouts). Uses exponential back-off between attempts. N retries mean N+1 total attempts.

    ```toml
    # Integer shorthand
    request-retries = 3
    ```

    ```
    # Table form (equivalent)
    [request-retries]
    max-attempts = 3
    ```

#### `request-cert`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    File path to an unencrypted client certificate for authentication. The certificate can be bundled with a private key (e.g., PEM) or used with a separate private key specified by `request-cert-key`.

    ```toml
    # Client certificate with bundled private key
    request-cert = "/path/to/client-cert.pem"
    ```

#### `request-cert-key`

!!! note ""

    **Type:** `String`  
    **Default:** `null`  

    File path to the private key for the client certificate when not bundled together.

    ```toml
    # Set certificate and separate private key
    request-cert = "/path/to/client-cert.crt"
    request-cert-key = "/path/to/private-key.key"
    ```

### Data Generation

The following settings control how Schemathesis generates test data for your API testing.

#### `generation.mode`

!!! note ""

    **Type:** `String`  
    **Default:** `"all"`  
    
    Test data generation mode. Controls whether Schemathesis generates valid data, invalid data, or both.
    
    Possible values:

    - `"positive"`: Generate only valid data according to the schema
    - `"negative"`: Generate only invalid data to test error handling
    - `"all"`: Generate both valid and invalid data
    
    ```toml
    [generation]
    mode = "negative"
    ```

#### `generation.max-examples`

!!! note ""

    **Type:** `Integer`  
    **Default:** `100`  

    Must be greater than or equal to 1.

    Schemathesis generates diverse examples based on your API schema, distributed across enabled generation modes (e.g., positive and negative test cases). See [Data Generation](../explanations/data-generation.md) for details.

    This setting has different effects depending on the test phase:

    - In **fuzzing** phase: Caps the cases generated per API operation
    - In **stateful** phase: Caps the number of distinct API call sequences
    - In **examples** and **coverage** phases: Has no effect, as these use predetermined test cases

    ```toml
    [generation]
    max-examples = 200
    ```

#### `generation.no-shrink`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `false`  

    Disable test case shrinking. When enabled, Schemathesis won't attempt to simplify failing test cases. This improves performance but makes test failures harder to debug.

    ```toml
    [generation]
    no-shrink = true
    ```

#### `generation.deterministic`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `false`  

    Enables deterministic mode, which eliminates random variation between tests. Useful for consistency in test outcomes.

    ```toml
    [generation]
    deterministic = true
    ```

#### `generation.allow-x00`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Controls whether to allow the generation of 'NULL' bytes (0x00) within strings. Some systems may not handle these bytes correctly.

    Set it to `false` when failures trace back to `\x00` in generated strings rather than to your own logic — see [Triaging Failures](../guides/triage.md).

    ```toml
    [generation]
    allow-x00 = false
    ```

#### `generation.allow-extra-parameters`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Controls whether Schemathesis produces unexpected query, header, cookie, or body parameters. Leave it enabled (default) to exercise `additionalProperties: false`; set it to `false` to skip generating those extras entirely.

    ```toml
    [generation]
    allow-extra-parameters = false
    ```

!!! info "Configuration file only"
    Unlike its siblings in this section, this option has no CLI flag. Set it in `schemathesis.toml`.

#### `generation.allow-whole-floats`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Controls whether integer fields in JSON bodies are also sent as floats with a zero fractional part (`2.0`). JSON Schema counts `2.0` as an integer from Open API 3.1 on; set it to `false` when your API rejects that form on purpose, for example with strict parsing.

    ```toml
    [generation]
    allow-whole-floats = false
    ```

!!! info "Configuration file only"
    This option has no CLI flag. Set it in `schemathesis.toml`.


#### `generation.exclude-header-characters`

!!! note ""

    **Type:** `String`  
    **Default:** `\r\n`  

    All characters from the given strings will be excluded from generated header values.

    ```toml
    [generation]
    exclude-header-characters = "\r\nABC"
    ```

#### `generation.codec`

!!! note ""

    **Type:** `String`  
    **Default:** `"utf-8"`  

    The codec used for generating strings. Defines the character encoding for string generation.

    ```toml
    [generation]
    codec = "ascii"
    ```

#### `generation.maximize`

!!! note ""

    **Type:** `String` or `Array[String]`  
    **Default:** `null`  
    
    Guide input generation to values more likely to expose bugs via targeted property-based testing.
    
    Possible values:

    - `"response_time"`: Focus on generating inputs that maximize response time
    
    ```toml
    [generation]
    maximize = "response_time"
    ```

!!! info "CLI Only"
    This option only applies when using the `schemathesis run` command.

#### `generation.with-security-parameters`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Controls whether to generate security parameters during testing. When enabled, Schemathesis will include appropriate security-related parameters in test data based on the API's security schemes defined in the schema.

    Set it to `false` when generated credentials overwrite the ones you configured and every response comes back `401`/`403` — see [Triaging Failures](../guides/triage.md).

    ```toml
    [generation]
    with-security-parameters = false
    ```

#### `generation.graphql-allow-null`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Controls whether `null` is used for optional arguments in generated GraphQL queries. Applicable only for GraphQL API testing.

    ```toml
    [generation]
    graphql-allow-null = false
    ```

#### `generation.database`

!!! note ""

    **Type:** `String`  
    **Default:** `.hypothesis/examples`  
    
    Storage for examples discovered by Schemathesis. Options:

    - `"none"`: Disable storage
    - `":memory:"`: Use temporary in-memory storage
    - File path: For persistent storage in a custom location

    By default, Schemathesis creates a directory-based example database in your current working directory under `.hypothesis/examples`. If this location is unusable, Schemathesis will emit a warning and use an alternative.

    ```toml
    [generation]
    database = ":memory:"
    ```

    Or for persistent storage:

    ```toml
    [generation]
    database = "./.schemathesis/examples/"
    ```

#### `generation.unique-inputs`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `false`  

    Force the generation of unique test cases. When enabled, Schemathesis will ensure that no duplicate test inputs are used within a single test phase.

    ```toml
    [generation]
    unique-inputs = true
    ```

### Application Analysis

Settings that control how Schemathesis inspects the application under test to improve generation. Analysis runs once per run at the project level and is not configurable per operation.

#### `analysis.constants.enabled`

!!! note ""

    **Type:** `Boolean`  
    **Default:** `true`  

    Reuse literal values from the application's Python source as candidate test data. When an app is loaded with `openapi.from_asgi`/`from_wsgi` (or a source is registered with `@schemathesis.python.constants`), the request handlers' source is read and the literals found there - identifiers, codes, enum members - are offered to generation, so free-form parameters occasionally receive a value the application recognizes.

    Set to `false` to disable all constant reuse for the project, including any registered sources.

    ```toml
    [analysis.constants]
    enabled = false
    ```

## Continuous Fuzzing

Settings for `st fuzz`.

#### `fuzz.max-time`

!!! note ""

    **Type:** `Integer`  
    **Default:** `null`  

    Stop fuzzing after this many seconds. Overrides the root [`max-time`](#max-time) for `st fuzz`.
    Without either, `st fuzz` runs until the first failure or interrupted.

    ```toml
    [fuzz]
    max-time = 3600
    ```
