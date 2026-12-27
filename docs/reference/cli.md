# Schemathesis CLI Reference

This reference details all the command-line options available in the Schemathesis CLI. The documentation is organized by command and subcommand to provide a clear structure of available options and their usage.

## Global Options

These options apply to all Schemathesis commands and must be placed **before** the command name:

```console
$ st --no-color run openapi.yaml
```

#### `--config-file PATH`

!!! note ""

    **Type**: `String (file path)`  
    **Default**: `null`  

    Path to the `schemathesis.toml` file to use. By default Schemathesis looks for `schemathesis.toml` in the current directory and its parents. See [Configuration](../configuration.md).

#### `--no-color`

!!! note ""

    Disables ANSI color output in the terminal. Use this option when running in environments where color codes may cause issues or when redirecting output to files.

#### `--version`

!!! note ""

    Print the Schemathesis version and exit.

The `run` and `fuzz` commands additionally accept `--no-color` and `--force-color` after the command name:

#### `--force-color`

!!! note ""

    Forces the use of ANSI color escape codes in terminal output, even in environments where Schemathesis would normally disable colors. Not available on `st replay`.

## `run`

The `run` command executes API tests against an API using a schema for test generation.

```console
$ st run [OPTIONS] LOCATION
```

!!! note "Required Parameter"

    **LOCATION**: Path to an OpenAPI (`.json`, `.yaml`, `.yml`), GraphQL SDL, WSDL (`.wsdl`), or gRPC descriptor-set (`.binpb`, `.pb`, `.protoset`) file; an OpenAPI, GraphQL or WSDL (`?wsdl`) URL; or a gRPC reflection target such as `grpc://localhost:50051`. This location defines the API surface to test.

### Basic Options

#### `-u, --url URL`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Specifies the base URL for the API under test. Required for file-based schemas.

    ```console
    $ st run openapi.yaml --url https://api.example.com
    ```

#### `--origin URL`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Specifies the API origin - scheme, host and port only. The base path comes from the schema's `basePath` or `servers[0].url`. Use it when the host is known only at run time, and `--url` when you want to set the path yourself. Mutually exclusive with `--url`.

    ```console
    $ st run openapi.yaml --origin http://127.0.0.1:8080
    ```

#### `-w, --workers VALUE`

!!! note ""

    **Type**: `Integer or "auto"`  
    **Default**: `1`  
    **Range**: `1-64` or `auto`  

    Specifies the number of concurrent workers for running unit test phases (examples, coverage, fuzzing). Use "auto" to automatically adjust based on available CPU cores.

    ```console
    $ st run openapi.yaml --workers 4
    ```

#### `--phases PHASES`

!!! note ""

    **Type**: `Comma-separated list`  
    **Default**: All phases enabled  
    **Possible values**: `examples`, `coverage`, `fuzzing`, `stateful`  

    Specifies which test phases to run.

    ```console
    $ st run openapi.yaml --phases examples,fuzzing
    ```

#### `--suppress-health-check CHECKS`

!!! note ""

    **Type**: `Comma-separated list`  
    **Default**: `[]`  
    **Possible values**: `data_too_large`, `filter_too_much`, `too_slow`, `large_base_example`, `all`  

    Disables specified health checks during test execution. Health checks identify potential problems with test generation or performance and may stop tests early with an error to prevent Schemathesis from hanging (e.g., when processing extremely complex schemas).

    ```console
    $ st run openapi.yaml --suppress-health-check too_slow,data_too_large
    ```

#### `--wait-for-schema SECONDS`

!!! note ""

    **Type**: `Float`  
    **Default**: `null`  
    **Range**: `≥1.0`  

    Maximum time in seconds to wait for the API schema to become available. Useful when testing services that take time to start up.

    ```console
    $ st run https://api.example.com/openapi.json --wait-for-schema 5.0
    ```

#### `--app MODULE:ATTRIBUTE`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Python ASGI or WSGI application to test in the same process, without a server. `LOCATION` is then the path the application serves its schema at, or an Open API file. A function that takes no arguments is called to create the application. See [Testing Python Apps](../guides/python-apps.md#from-the-command-line).

    ```console
    $ st run /openapi.json --app project.asgi:app
    ```

#### `--warnings WARNINGS`

!!! note ""

    **Type**: `String or comma-separated list`  
    **Default**: All warnings enabled  
    **Possible values**: `off`, `missing_auth`, `base_url_mismatch`, `missing_test_data`, `validation_mismatch`, `missing_deserializer`, `unused_openapi_auth`, `unsupported_regex`, `method_not_allowed`, `constants_extraction`, `unmatched_filter`, `unresolvable_reference`, `low_valid_rate`, `rate_limited`, `dictionary_mismatch`, `timeout_units`, `unsupported_field`, `not_served`, `state_conflict`  

    Control which warnings are displayed during test execution. Warnings help identify test configuration issues but don't stop execution. See the [Warnings reference](warnings.md) for what each one signals.

    ```console
    # Disable all warnings
    $ st run openapi.yaml --warnings off
    
    # Enable only authentication warnings
    $ st run openapi.yaml --warnings missing_auth
    
    # Enable multiple specific warnings
    $ st run openapi.yaml --warnings missing_auth,validation_mismatch
    ```

### Validation

#### `-c, --checks CHECKS`

!!! note ""

    **Type**: `Comma-separated list`  
    **Default**: All checks enabled  
    **Possible values**: `not_a_server_error`, `status_code_conformance`, `content_type_conformance`, `response_headers_conformance`, `response_schema_conformance`, `negative_data_rejection`, `positive_data_acceptance`, `missing_required_header`, `unsupported_method`, `allow_header_conformance`, `use_after_free`, `ensure_resource_availability`, `ignored_auth`, `object_level_authorization`, `all`  

    Specifies which checks to run against API responses. See the [Checks reference](checks.md) for what each one validates.

    ```console
    $ st run openapi.yaml --checks not_a_server_error,response_schema_conformance
    ```

#### `--exclude-checks CHECKS`

!!! note ""

    **Type**: `Comma-separated list`  
    **Default**: `[]`  
    **Possible values**: `not_a_server_error`, `status_code_conformance`, `content_type_conformance`, `response_headers_conformance`, `response_schema_conformance`, `negative_data_rejection`, `positive_data_acceptance`, `missing_required_header`, `unsupported_method`, `allow_header_conformance`, `use_after_free`, `ensure_resource_availability`, `ignored_auth`, `object_level_authorization`, `all`  

    Specifies which checks to skip during testing.

    ```console
    $ st run openapi.yaml --checks all --exclude-checks response_schema_conformance
    ```

#### `--max-failures COUNT`

!!! note ""

    **Type**: `Integer`  
    **Default**: `null`  
    **Range**: `≥1`  

    Terminates the test suite after reaching a specified number of failures or errors.

    ```console
    $ st run openapi.yaml --max-failures 5
    ```

#### `--max-time SECONDS`

!!! note ""

    **Type**: `Integer`  
    **Default**: `null`  
    **Range**: `≥1`  

    Time budget for the whole run. Each phase gets a share of it, then fuzzing and stateful testing
    repeat with fresh data until the budget is spent.

    ```console
    $ st run openapi.yaml --max-time 600
    ```

#### `--continue-on-failure`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    When enabled, continues executing all test cases within a scenario, even after encountering failures.

    ```console
    $ st run openapi.yaml --continue-on-failure
    ```

#### `--baseline PATH`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    File recording the failures you have accepted. Failures it lists are reported but do not fail the run, and a run pointed at a path that does not exist creates the file. An entry is keyed on the operation, the check, the failure class and a signature, so a second, genuinely different failure of the same shape on the same operation is absorbed by it. Equivalent to setting [`baseline`](configuration.md#baseline) in the config file. See the [Baseline guide](../guides/baseline.md).

    ```console
    $ st run openapi.yaml --baseline schemathesis-baseline.json
    ```

#### `--baseline-update`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Merges the failures of this run into an existing baseline file, preserving annotations you added by hand. Requires a baseline path from `--baseline` or the config file.

    ```console
    $ st run openapi.yaml --baseline-update
    ```

#### `--baseline-prune`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Drops baseline entries this run tested and did not reproduce. Entries for operations the run never reached are kept. Requires a baseline path from `--baseline` or the config file.

    ```console
    $ st run openapi.yaml --baseline-prune
    ```

#### `--max-response-time SECONDS`

!!! note ""

    **Type**: `Float`  
    **Default**: `null`  
    **Range**: `>0.0`  

    Maximum allowed API response time in seconds. Responses exceeding this limit will be reported as failures.

    ```console
    $ st run openapi.yaml --max-response-time 2.5
    ```

### Filtering

Schemathesis provides various ways to filter which operations are tested. `TYPE` is one of `path`, `method`, `name`, `tag`, or `operation-id`.

#### `--include-TYPE VALUE` / `--exclude-TYPE VALUE`

!!! note ""

    **Type**: `String (multiple allowed)`  

    Include or exclude operations by exact match on path, method, name, tag, or operation-id. A tag also matches its descendant tags declared with the Open API 3.2 `parent` field.

    ```console
    $ st run openapi.yaml --include-tag users
    $ st run openapi.yaml --exclude-method DELETE
    ```

#### `--include-TYPE-regex PATTERN` / `--exclude-TYPE-regex PATTERN`

!!! note ""

    **Type**: `String (regex pattern, multiple allowed)`  

    Include or exclude operations matching a regular expression pattern on path, method, name, tag, or operation-id.

    ```console
    $ st run openapi.yaml --include-path-regex "/api/v1/.*"
    $ st run openapi.yaml --exclude-tag-regex "admin|internal"
    ```

#### `--include-by EXPR` / `--exclude-by EXPR`

!!! note ""

    **Type**: `String (expression)`  

    Include or exclude operations using a custom expression. The expression must start with a JSON Pointer.

    ```console
    $ st run openapi.yaml --include-by "/tags/0 == 'user'"
    ```

#### `--exclude-deprecated`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Skip deprecated API operations.

    ```console
    $ st run openapi.yaml --exclude-deprecated
    ```

### Network

The following options control how Schemathesis makes network requests to the API under test:

#### `-H, --header NAME:VALUE`

!!! note ""

    **Type**: `String (multiple allowed)`  

    Add custom HTTP headers to all API requests. This option can be specified multiple times.

    ```console
    $ st run openapi.yaml \
      --header "X-API-Key: abcdef123456" \
      --header "Accept-Language: en-US"
    ```

#### `-a, --auth USER:PASS`

!!! note ""

    **Type**: `String`  

    Authenticate all API requests with basic authentication.

    ```console
    $ st run openapi.yaml --auth username:password
    ```

#### `--auth-wfc PATH`

!!! note ""

    **Type**: `String`  

    Authenticate all API requests using a [Web Fuzzing Commons](https://github.com/WebFuzzing/Commons) auth file.
    Equivalent to setting [`auth.wfc.path`](configuration.md#authwfc) in the config file.

    ```console
    $ st run openapi.yaml --auth-wfc ./market-auth.yaml
    ```

#### `--auth-wfc-user NAME`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Name of the entry to use when the auth file defines several users. When omitted and the file lists more than one entry, Schemathesis tries each entry in document order per operation, moving on from the ones an operation rejects with `403`, and keeping the first entry the operation accepts.

    ```console
    $ st run openapi.yaml --auth-wfc ./market-auth.yaml --auth-wfc-user admin
    ```

#### `--proxy URL`

!!! note ""

    **Type**: `String`  

    Set the proxy for all network requests.

    ```console
    $ st run openapi.yaml --proxy http://localhost:8080
    ```

#### `--tls-verify TEXT`

!!! note ""

    **Type**: `String or Boolean`  
    **Default**: `true`  

    Path to CA bundle for TLS verification, or 'false' to disable TLS verification.

    ```console
    $ st run openapi.yaml --tls-verify false
    $ st run openapi.yaml --tls-verify /path/to/ca-bundle.pem
    ```

#### `--rate-limit TEXT`

!!! note ""

    **Type**: `String`  
    **Format**: `<limit>/<duration>`  

    Specify a rate limit for test requests. Supports 's' (seconds), 'm' (minutes), and 'h' (hours) as duration units.

    Pass `auto` instead of a fixed limit to send requests without throttling and wait for the duration in the `Retry-After` header whenever the API responds with `429`.

    ```console
    $ st run openapi.yaml --rate-limit 100/m
    $ st run openapi.yaml --rate-limit 5/s
    $ st run openapi.yaml --rate-limit auto
    ```

#### `--max-redirects INTEGER`

!!! note ""

    **Type**: `Integer`  
    **Default**: `30`  
    **Range**: `>=0`  

    Maximum number of redirects to follow for each network request during tests. Set to `0` to disable redirect following entirely. Redirects to another host are never followed.

    ```console
    $ st run openapi.yaml --max-redirects 5
    ```

#### `--request-timeout SECONDS`

!!! note ""

    **Type**: `Float`  
    **Default**: `10.0`  
    **Range**: `>0.0`  

    Timeout limit, in seconds, for each network request during tests. This is the maximum time to wait for a response before aborting the request.

    ```console
    $ st run openapi.yaml --request-timeout 5.0
    ```

#### `--request-retries N`

!!! note ""

    **Type**: `Integer`  
    **Default**: `0`  
    **Range**: `>=0`  

    Number of times to retry a request on network-level failures (connection errors, timeouts). Uses exponential back-off between attempts. N retries mean N+1 total attempts.

    ```console
    $ st run openapi.yaml --request-retries 3
    ```

#### `--request-cert PATH`

!!! note ""

    **Type**: `String (file path)`  

    File path of unencrypted client certificate for authentication. The certificate can be bundled with a private key (e.g., PEM) or used with a separate private key.

    ```console
    $ st run openapi.yaml --request-cert /path/to/client-cert.pem
    ```

#### `--request-cert-key PATH`

!!! note ""

    **Type**: `String (file path)`  

    Specify the file path of the private key for the client certificate when not bundled together.

    ```console
    $ st run openapi.yaml \
      --request-cert /path/to/client-cert.crt \
      --request-cert-key /path/to/private-key.key
    ```

### Output

These options control the reporting and output format of test results:

#### `--report FORMAT`

!!! note ""

    **Type**: `Comma-separated list`  
    **Possible values**: `junit`, `vcr`, `har`, `ndjson`, `json`, `wfc`, `pytest`, `gitlab`, `allure`, `html`  

    Generate test reports in specified formats as a comma-separated list.

    ```console
    $ st run openapi.yaml --report junit,har
    ```

#### `--report-dir DIRECTORY`

!!! note ""

    **Type**: `String`  
    **Default**: `schemathesis-report`  

    Directory to store all report files.

    ```console
    $ st run openapi.yaml --report junit --report-dir ./test-reports
    ```

#### `--report-junit-path FILENAME`

!!! note ""

    **Type**: `String`  

    Custom path for JUnit XML report. Enables the report.

    ```console
    $ st run openapi.yaml --report-junit-path ./custom-junit.xml
    ```

#### `--report-vcr-path FILENAME`

!!! note ""

    **Type**: `String`  

    Custom path for VCR cassette. Enables the report.

    ```console
    $ st run openapi.yaml --report-vcr-path ./custom-vcr.yaml
    ```

#### `--report-har-path FILENAME`

!!! note ""

    **Type**: `String`  

    Custom path for HAR file. Enables the report.

    ```console
    $ st run openapi.yaml --report-har-path ./custom-har.json
    ```

#### `--report-ndjson-path FILENAME`

!!! note ""

    **Type**: `String`  

    Custom path for NDJSON events file. Enables the report. This format exports all engine events as newline-delimited JSON, useful for analysis and tooling integration. Not applicable to the pytest plugin.

    ```console
    $ st run openapi.yaml --report-ndjson-path ./events.ndjson
    ```

#### `--report-json-path FILENAME`

!!! note ""

    **Type**: `String`  

    Custom path for the JSON run report. Enables the report. This format exports the run's verdict as a single JSON document — operation counts, phase statuses, grouped failures and errors, and warnings — so CI can read what a run was worth without scraping the terminal. Not applicable to the pytest plugin.

    ```console
    $ st run openapi.yaml --report-json-path ./report.json
    ```

#### `--report-wfc-path FILENAME`

!!! note ""

    **Type**: `String`

    Custom path for a [Web Fuzzing Commons Report](https://github.com/WebFuzzing/Commons). Enables the report. Schemathesis exports REST findings using WFC fault codes. Checks without an upstream WFC code use Schemathesis-specific 9xx codes: 904 for invalid input accepted with a non-2xx status, 905 for unsupported-method responses without a matching WFC code, and 906 for object-level authorization bypasses. Schemathesis writes a shell script with curl commands that reproduce each reported failure next to the report, named after it (e.g. `wfc-report.sh`).

    ```console
    $ st run openapi.yaml --report-wfc-path ./wfc-report.json
    ```

#### `--report-pytest-path FILENAME`

!!! note ""

    **Type**: `String`

    Custom path for a pytest file with one test per reported failure. Enables the report. Each test sends the recorded requests with `requests` and asserts the status codes the run observed, so it passes while the bug exists and the server holds the data the run saw, and fails once the behavior changes. Stateful failures replay the whole chain with the recorded values. The default file name, `test_schemathesis_<timestamp>.py`, matches pytest's test discovery. Sensitive values are masked unless `--output-sanitize false` is set. Not applicable to the pytest plugin.

    ```console
    $ st run openapi.yaml --report-pytest-path ./test_regressions.py
    ```

#### `--report-gitlab-path FILENAME`

!!! note ""

    **Type**: `String`

    Custom path for a [GitLab security report](https://docs.gitlab.com/user/application_security/api_fuzzing/). Enables the report. Each failing check on an operation becomes one vulnerability in the merge request widget and the Vulnerability Report (GitLab Ultimate).

    Each vulnerability shows a curl command that reproduces it and links a HAR file with the full exchange. Schemathesis writes the HAR files next to the report, into a directory named after it: `gl-api-fuzzing-report/` for `gl-api-fuzzing-report.json`, `<name>.assets/` for a path without an extension. The report links them when `CI_JOB_URL` and `CI_PROJECT_DIR` are set, as they are in GitLab CI jobs.

    Three checks report a CWE identifier and a severity: `ignored_auth` when the API accepts the request, `object_level_authorization` and `use_after_free`. The first two also report an OWASP identifier. Other findings have `Unknown` severity.

    ```console
    $ st run openapi.yaml --report-gitlab-path ./gl-api-fuzzing-report.json
    ```

#### `--report-allure-path DIRECTORY`

!!! note ""

    **Type**: `String (directory path)`  

    Directory for Allure result files. Enables the report. Requires the `allure` extra (`pip install 'schemathesis[allure]'`). See the [Allure Integration guide](../guides/allure.md).

    ```console
    $ st run openapi.yaml --report-allure-path ./allure-results
    ```

#### `--report-html-path DIRECTORY`

!!! note ""

    **Type**: `String (directory path)`  

    Directory for the HTML report, which it enables: an `index.html` page with the verdict, warnings, failures with commands to reproduce them, and the run's settings. The page works offline: store it as a CI artifact and open it from the file system.

    ```console
    $ st run openapi.yaml --report-html-path ./html-report
    ```

#### `--report-preserve-bytes`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Retain exact byte sequence of payloads in cassettes, encoded as base64.

    ```console
    $ st run openapi.yaml --report vcr --report-preserve-bytes
    ```

#### `--output-sanitize BOOLEAN`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Enable or disable automatic output sanitization to obscure sensitive data.

    ```console
    $ st run openapi.yaml --output-sanitize false
    ```

#### `--output-truncate BOOLEAN`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Truncate schemas and responses in error messages for improved readability.

    ```console
    $ st run openapi.yaml --output-truncate false
    ```

### Data Generation

These options control how Schemathesis generates test data for API testing:

#### `-m, --mode MODE`

!!! note ""

    **Type**: `String`  
    **Default**: `all`  
    **Possible values**: `positive`, `negative`, `all`  

    Test data generation mode. Controls whether Schemathesis generates valid data, invalid data, or both.

    ```console
    $ st run openapi.yaml --mode all
    ```

#### `-n, --max-examples COUNT`

!!! note ""

    **Type**: `Integer`  
    **Range**: `≥1`  

    Caps the number of generated test cases. The effect depends on the test phase:

    - In **fuzzing** phase: Caps the cases generated per API operation
    - In **stateful** phase: Caps the number of distinct API call sequences
    - In **examples** and **coverage** phases: Has no effect, as these use predetermined test cases

    Schemathesis generates diverse examples based on your API schema, distributed across enabled generation modes (e.g., positive and negative test cases). See [Data Generation](../explanations/data-generation.md) for details.

    ```console
    $ st run openapi.yaml --max-examples 100
    ```

#### `--seed INTEGER`

!!! note ""

    **Type**: `Integer`  

    Random seed for reproducible test runs. Setting the same seed value will result in the same sequence of generated test cases.

    ```console
    $ st run openapi.yaml --seed 42
    ```

#### `--no-shrink`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Disable test case shrinking. Makes test failures harder to debug but improves performance.

    ```console
    $ st run openapi.yaml --no-shrink
    ```

#### `--generation-deterministic`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Enables deterministic mode, which eliminates random variation between tests.

    ```console
    $ st run openapi.yaml --generation-deterministic
    ```

#### `--generation-allow-x00 BOOLEAN`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Whether to allow the generation of 'NULL' bytes within strings.

    ```console
    $ st run openapi.yaml --generation-allow-x00 false
    ```

#### `--generation-codec TEXT`

!!! note ""

    **Type**: `String`  
    **Default**: `utf-8`  

    The codec used for generating strings. Defines the character encoding for string generation.

    ```console
    $ st run openapi.yaml --generation-codec ascii
    ```

#### `--generation-maximize METRIC`

!!! note ""

    **Type**: `String`  
    **Possible values**: `response_time`  

    Guide input generation to values more likely to expose bugs via targeted property-based testing.

    ```console
    $ st run openapi.yaml --generation-maximize response_time
    ```

#### `--generation-with-security-parameters BOOLEAN`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Whether to generate security parameters during testing.

    ```console
    $ st run openapi.yaml --generation-with-security-parameters false
    ```

#### `--generation-graphql-allow-null BOOLEAN`

!!! note ""

    **Type**: `Boolean`  
    **Default**: `true`  

    Whether to use `null` values for optional arguments in GraphQL queries. Applicable only for GraphQL API testing.

    ```console
    $ st run openapi.yaml --generation-graphql-allow-null false
    ```

#### `--generation-database TEXT`

!!! note ""

    **Type**: `String`  
    **Default**: `.hypothesis/examples`  

    Storage for examples discovered by Schemathesis. Use `none` to disable, `:memory:` for temporary storage, or specify a file path for persistent storage.

    ```console
    $ st run openapi.yaml --generation-database ":memory:"
    $ st run openapi.yaml --generation-database ./schemathesis_examples.db
    ```

#### `--generation-unique-inputs`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Force the generation of unique test cases. When enabled, Schemathesis will ensure that no duplicate test inputs are used within a single test phase.

    ```console
    $ st run openapi.yaml --generation-unique-inputs
    ```

## `fuzz`

The `fuzz` command continuously generates multi-step API scenarios.

```console
$ st fuzz [OPTIONS] SCHEMA
```

`st fuzz` accepts all options from [`st run`](#run) except `--phases`, `--no-shrink`, and `--max-examples`.

### Fuzzing Options

#### `--max-time SECONDS`

!!! note ""

    **Type**: `Integer`  
    **Default**: `null`  

    Stop fuzzing after this many seconds. Without this option, `st fuzz` runs until the first failure or interrupted.

    ```console
    $ st fuzz openapi.yaml --max-time 3600
    ```

## `replay`

The `replay` command re-runs cases that failed a previous `run` or `fuzz`. Failing cases are recorded automatically as crash files under the project cache directory; see [Replaying Failures](../guides/crash-reproduction.md).

```console
$ st replay [OPTIONS] [PATH]
```

!!! note "Optional Parameter"

    **PATH**: What to replay. Omit it to replay every recorded crash for the project. Otherwise pass a crash file, a directory of crash files, or a case ID (as printed in the `Reproduce with:` block of a failing run).

    ```console
    $ st replay
    $ st replay Xt9Kp2
    $ st replay .schemathesis/myapi/cache/crashes/3f2a9c1b07de/abc123.json
    ```

### Options

#### `--url URL`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Override the base URL recorded in the crash file, for replaying against a different environment.

    ```console
    $ st replay --url https://staging.example.com
    ```

#### `--schema-location TEXT`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Override the schema location used to reload operations. Required when the location recorded in the crash file is unreachable (e.g. crash files copied from CI).

    ```console
    $ st replay --schema-location ./openapi.json
    ```

#### `--app MODULE:ATTRIBUTE`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Python ASGI or WSGI application to replay against in the same process, as in `st run`.

    ```console
    $ st replay Xt9Kp2 --app project.asgi:app
    ```

#### `--keep`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Retain crash files for cases that now pass. By default, fixed crashes are removed so the directory reflects only what is still broken.

    ```console
    $ st replay --keep
    ```

#### `-H, --header NAME:VALUE`

!!! note ""

    **Type**: `String (multiple allowed)`  

    Add custom HTTP headers to every replayed request, overriding headers from the config file. Use it to provide credentials that were masked in the crash file.

    ```console
    $ st replay --header "Authorization: Bearer $TOKEN"
    ```

#### `-a, --auth USER:PASS`

!!! note ""

    **Type**: `String`  

    Authenticate every replayed request with basic authentication.

    ```console
    $ st replay --auth username:password
    ```

#### `--auth-wfc PATH`

!!! note ""

    **Type**: `String`  

    Authenticate every replayed request using a [Web Fuzzing Commons](https://github.com/WebFuzzing/Commons) auth file.

    ```console
    $ st replay --auth-wfc ./market-auth.yaml
    ```

#### `--auth-wfc-user NAME`

!!! note ""

    **Type**: `String`  
    **Default**: `null`  

    Name of the entry to use when the auth file defines several users.

    ```console
    $ st replay --auth-wfc ./market-auth.yaml --auth-wfc-user admin
    ```

## `explain`

The `explain` command prints what a failure code means, the checks that report it, common causes and fixes, and how to allow or turn it off. Every failure in the output starts with its code, and reports include it too: the `code` field in NDJSON and JSON, the `message` attribute in JUnit.

```console
$ st explain [OPTIONS] [CODE]
```

!!! note "Required Parameter"

    **CODE** (unless `--list` is given): A failure code (`ST108` or `108`, any case) or a check name (`response_schema_conformance`, which lists the codes the check reports).

    ```console
    $ st explain ST108
    $ st explain response_schema_conformance
    ```

An unknown value exits with code `2` and suggests a close match when one exists.

#### `--list`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    List every failure code with its title and summary, grouped by the code's hundreds digit.

    ```console
    $ st explain --list
    ```

#### `--force-color`

!!! note ""

    **Type**: `Flag`  
    **Default**: `false`  

    Color the output even when it is not a terminal.

## Exit codes

Schemathesis uses predictable exit codes so automation can interpret results:

- `0` — All configured checks passed
- `1`: A check failed, a bug was reported, a warning listed in [`fail-on`](warnings.md#advanced-configuration) fired, or an [extension](../guides/extending-cli.md#fail-the-run) failed the run
- `2`: Schemathesis could not do its job: invalid options or configuration, a schema that fails to load, an internal error, or a run that tested nothing (the schema defines no operations, no operations matched the filters, or every selected operation was skipped)
- `130`: The run was interrupted with Ctrl+C before it finished, even if it had already found failures
