# Warnings

Schemathesis emits warnings when tests only cover error paths (HTTP 4xx) instead of hitting business logic, highlighting situations where your test configuration may need adjustment.

Warnings appear in your CLI output and don't stop test execution but indicate areas for improvement.

!!! note ""
    Percentages are computed for each individual operation after all scenarios finish, so warnings fire per-endpoint when its error rate crosses the threshold
    An operation that never accepted a valid request gets the warning for its most common rejection, even below the threshold

| Warning | Signals | Quick fix |
| --- | --- | --- |
| `missing_auth` | Most interactions returned 401/403 | Provide valid credentials via `--auth`, custom headers, or config |
| `base_url_mismatch` | Everything returned 404 and `--url` omits the path the schema declares | Add the path, e.g. `--url http://localhost:8080/api` |
| `missing_test_data` | Generated parameters hit non-existent resources (404 or 410) | Seed known IDs / payloads in your config file |
| `validation_mismatch` | Schema constraints differ from real validation (lots of 4xx) | Tighten schema or extend generators to match runtime rules |
| `missing_deserializer` | Structured responses lack a registered deserializer | Register one via `@schemathesis.deserializer` or align `content` types with actual formats |
| `unused_openapi_auth` | Configured OpenAPI auth scheme doesn't exist in schema | Check scheme name matches `securitySchemes` (check for typos) |
| `method_not_allowed` | Operation consistently returned `405 Method Not Allowed` | Verify the server accepts this method, or remove the operation from the schema |
| `constants_extraction` | A registered `@schemathesis.python.constants` source could not be scanned | Return your app or importable modules from the source |
| `unmatched_filter` | A filter expression matched no API operation | Fix the typo, or update the filter if the operation was renamed |
| `unresolvable_reference` | A parameter, request body, or response schema names a component that does not exist | Define the missing component, or drop the reference from the schema |
| `rate_limited` | Most interactions returned 429 Too Many Requests | Slow requests down with `--rate-limit` |
| `dictionary_mismatch` | Most entries of a dictionary fail the schema of the parameter they are bound to | Fix the entries, or bind the dictionary to a matching parameter |
| `timeout_units` | `request-timeout` or `max_response_time` is 1000 seconds or more | Give the value in seconds |
| `unsupported_field` | A gRPC or SOAP request message has a field Schemathesis does not generate | Fill the field with a `map_body` hook |
| `not_served` | Every request to an operation got a response saying the server does not serve it | Point `--url` at the server that serves it, or exclude it |
| `state_conflict` | An operation never succeeded and mostly returned conflicts, like `409` | Bring the resource to the state the operation needs, or send unique values |
| `low_valid_rate` (opt-in) | An operation accepted only a small share of the requests sent to it | Provide real identifiers, or align the schema with the constraints the API enforces |

## Available Warnings

### `missing_auth`

```
Authentication failed: 1 operation returned only 401/403 responses

401 Unauthorized (1 operation):
  - GET /basic

💡 Ensure valid authentication credentials are set via `--auth` or `-H`
```

**Trigger**: At least 90% of requests returned HTTP 401 or 403, or a SOAP fault about a WS-Security login.

In this situation, most likely the credentials are missing or invalid/insufficient. Re-check if you provided proper auth.

### `base_url_mismatch`

```
Base URL may be missing a path: 12 operations returned only 404 Not Found

  - GET /users
  - POST /users

💡 The schema declares a base path; try `--url http://localhost:8080/api`
```

`--url` is the complete base URL - Schemathesis does not merge `basePath` or `servers` from the
schema, because the API under test may be deployed anywhere. When every request 404s and the
schema declares a path the given URL lacks, that difference is the likely cause.

### `missing_test_data`

```
Missing test data: 2 operations repeatedly returned 404 Not Found, preventing 
tests from reaching your API's core logic

  - GET /users/{user_id}
  - PATCH /users/{user_id}

💡 Provide realistic parameter values in your config file so tests can access 
existing resources
```

**Trigger**: At least 10% of requests returned HTTP 404 or 410

When API returns HTTP 404 or 410, it likely means that some resource was not found and it happens most often with purely generated data. To force Schemathesis to use known valid parameters, you can provide them via a config file:

```toml
[[operations]]
include-name = "GET /users/{user_id}"
parameters = { user_id = 42 }
```

For an operation no link points at, the warning names the operation that appears to provide its data. That comes from the inferred dependency graph, so it reports what the schema shows, not what the API can do.

For GraphQL, the trigger is a response body rather than a status code: the warning fires when no positive request for an operation ever came back with `data`. Provide argument values via a [fuzz dictionary](../guides/fuzz-dictionary.md) so queries can return data.

### `validation_mismatch`

```
Schema validation mismatch: 1 operation mostly rejected generated data due 
to validation errors, indicating schema constraints don't match API validation

  - GET /test

💡 Check your schema constraints - API validation may be stricter 
than documented
```

**Trigger**: At least 10% of requests returned HTTP 4XX, excluding 401, 403, 404, 409, 410, and 429

The tested API rejects a lot of data - while technically it is a valid behavior, it means that Schemathesis' tests don't reach deep into the API's business logic and cover mostly the validation layer.

As Schemathesis uses API schema to generate data, the most probable cause is that the schema is too rough and does not match the real API behavior, which leads to rejecting the generated data. 

To mitigate it, re-check the real validation rules and update your API schema so they match. Alternatively you can [extend](../guides/extending.md) Schemathesis so it generates data which is more likely to pass validation.

### `missing_deserializer`

```
Schema validation skipped: 1 operation cannot validate application/xml responses due to missing deserializers

application/xml (1 operation):
  - GET /reports (200)
```

!!! tip
    Register a deserializer with [@schemathesis.deserializer](../guides/custom-response-deserializers.md) to enable validation

**Trigger**: Operation responses declare structured schemas (objects / arrays) for a media type, but Schemathesis has no deserializer registered for that `content-type`.

When this warning appears, Schemathesis skips validation of responses in that media type because it cannot deserialize the body. Responses in other media types of the same operation are still validated. Restore validation by:

- Registering a deserializer for the media type via `@schemathesis.deserializer()` so the payload is converted into Python data.
- Updating the schema to advertise the actual media type (for example `application/json`) if the server already returns JSON.
- Omitting structured schemas for truly binary responses; without a schema, Schemathesis won't expect to validate those payloads.

### `unused_openapi_auth`

```
Unused OpenAPI auth: 1 configured auth scheme not used in the schema

  'ApiKeyHeadr' - Did you mean 'ApiKeyHeader'?
```

**Trigger**: Configured OpenAPI auth scheme is not defined in the schema's `securitySchemes`.

This warning appears when `[auth.openapi.<scheme>]` references a scheme that doesn't exist in your OpenAPI spec. Verify the scheme name matches your schema's `securitySchemes` exactly - Schemathesis will suggest corrections for likely typos.

See the [Authentication Guide](../guides/auth.md#openapi-aware-authentication) for details.

### `method_not_allowed`

```
Method Not Allowed: 1 operation consistently returned `405 Method Not Allowed`, skipped from later phases

  - POST /missing

💡 Verify the server actually accepts these methods, or remove them from the schema if unsupported
```

**Trigger**: An operation produced a streak of `405 Method Not Allowed` responses with no other status codes, and the schema does not declare `405` (or a `4XX`/`default` family covering it) as a documented response.

Schemathesis stops scheduling the operation in subsequent phases to free budget for operations that can actually be tested. The streak length required is small — a single non-405 response anywhere cancels the streak, so this fires only when an operation never returns anything else.

Common causes: a typo in the path, a method declared in the schema that the server doesn't implement, or an environment-specific routing layer that 405s for the configured base URL. If `405` is a legitimate documented response for the operation, list it under `responses:` in the schema and the warning will not fire.

### `constants_extraction`

```
Constant reuse skipped: 1 registered source could not be scanned

  - `my_constants` resolved to no modules to scan

💡 Check that each `@schemathesis.python.constants` source returns your app or modules
```

**Trigger**: A source registered with `@schemathesis.python.constants` either raised while running or resolved to nothing importable, so no literals could be collected from it.

This fires only for explicitly registered sources — automatic extraction from an app loaded via `from_asgi`/`from_wsgi` stays silent when it simply finds no reusable values. Common causes: the source raises at call time, or names a module that fails to import. A source that resolves to real modules with no reusable literals is not reported.

### `unmatched_filter`

```
Unmatched filters: 1 filter matched no API operations

  - --include-name 'GET /uesrs' (did you mean 'GET /users'?)

💡 Check the filter for a typo, or update it if the operation was renamed
```

**Trigger**: A filter expression you passed on the command line matched none of the operations in the schema. The closest operation name is suggested when one is close enough.

Almost always a typo or an operation that was renamed in the schema while the filter kept the old name.

### `unresolvable_reference`

```
Unresolvable references: 1 operation skipped parts of the schema

  - GET /things
    `query` parameter `filter` - unresolvable reference `#/components/schemas/Missing`
    response `404` - unresolvable reference `#/components/schemas/ExceptionResponse`

💡 Resolve these references so the skipped parts get tested
```

**Trigger**: A `$ref` points at a component the document does not define. The rest of the operation is tested as usual:

- An **optional parameter** is left out of every generated request.
- A **response schema** or **response header schema** is not validated, and every other check still runs against that response.

A **required request body** with the same problem keeps the operation testable in exactly one way: the coverage phase sends the request without a body, which the schema already declares invalid. No other case can be trusted for that operation — every request would be missing the body — so the other phases skip it and no valid data is ever claimed to have been sent.

Any other **required** parameter with the same problem is a hard schema error instead — a path, query, header, or cookie parameter has no meaningful absent state, so the operation cannot be tested at all and is reported under "Schema Errors".

### `rate_limited`

```
Rate limited: 1 operation mostly returned 429 Too Many Requests, leaving the logic behind them untested

  - POST /items

💡 Send requests no faster than the API allows with `--rate-limit`, e.g. `--rate-limit=100/m`
```

**Trigger**: At least 90% of requests to an operation returned HTTP 429.

The rate limiter responded instead of the API, so the run passes without reaching the operation's logic. These responses are not counted as data rejections, so [`validation_mismatch`](#validation_mismatch) stays silent for them. Set [`rate-limit`](configuration.md#rate-limit) to the rate the API allows, or raise the server's limit for the test client.

### `dictionary_mismatch`

```
Dictionary mismatch: 1 dictionary binding with entries that mostly fail the bound parameter's schema

  - `ids` bound to `path.item_id`: 9 of 10 entries do not match the parameter schema and are used only in negative cases. Example: "a" is not of type "integer"

💡 Fix the entries, or bind the dictionary to a parameter whose schema they match
```

**Trigger**: More than half of the entries a [fuzz dictionary](../guides/fuzz-dictionary.md) provides to a parameter fail that parameter's schema. Reported once per dictionary and parameter, before any request is sent.

Positive cases use only the entries that match the schema, so such a dictionary is barely used and the run does not say why. A dictionary meant for negative testing mismatches on purpose; leave `dictionary_mismatch` out of `display` under `[warnings]` to silence it.

### `timeout_units`

```
⚠️  `--request-timeout=2000` is 33 minutes; Schemathesis takes seconds. Did you mean `--request-timeout=2`?
```

**Trigger**: [`request-timeout`](configuration.md#request-timeout) or the `max_response_time` check limit is 1000 seconds or more. Shown right after the header, before the schema is loaded.

Schemathesis 3 took these values in milliseconds, so a value this large is usually a leftover. Long timeouts are legitimate for slow or streaming endpoints; leave `timeout_units` out of `display` under `[warnings]` to silence it. This warning never fails the run, even with `fail-on`.

### `unsupported_field`

```
Unsupported fields: 1 operation sent requests without some fields

  - types.Types/Envelope
    `types.Envelope.payload` - `google.protobuf.Any` is not generated

💡 Fill these fields with a `map_body` hook, or `before_call` for coverage cases
```

**Trigger**: A gRPC request message has a `google.protobuf.Any` field, or a SOAP request message has an optional element or attribute of an unsupported type, directly or in a nested message. Schemathesis leaves the field out of every request. To send one, set it in a [`map_body`](../guides/extending.md) hook; the coverage phase skips `map_body`, so set it in a `before_call` hook there.

### `not_served`

```
Not served: 1 operation returned only statuses saying the server does not serve them, leaving them untested

  - types.Types/Scalars

💡 Point `--url` at the server that serves these operations, or exclude them from the run
```

**Trigger**: Every request to an operation returned gRPC `UNIMPLEMENTED`. A descriptor set often lists services that another server or port serves. Such responses never fail `not_a_server_error`, so the run passes without testing the operation.

### `state_conflict`

```
State conflict: 1 operation never returned a successful response

  - GET /reports/{report_id}/file (only 409 Conflict)
    {"detail":"Report is still being generated"}

💡 The requests were well-formed, but the resource state did not allow them. Use a resource that is ready via `parameters` in your config file, or run the operation it depends on first
```

**Trigger**: No request to an operation succeeded, and conflicts were the most common response to valid requests. A conflict is HTTP `409` or gRPC `ALREADY_EXISTS`, `FAILED_PRECONDITION`, `ABORTED` and `OUT_OF_RANGE`. If your API reports conflicts with another status, tell Schemathesis with a [`classify_call_outcome`](hooks.md#request-lifecycle-hooks) hook.

The line under the operation is one of the responses, which usually says what blocks it:

- **The resource is not ready, or needs another operation first** - prepare one before the run and set its ID through `parameters` in an `[[operations]]` section:

    ```toml
    [[operations]]
    include-name = "GET /reports/{report_id}/file"
    parameters = { "path.report_id" = 42 }
    ```

    For gRPC, set it in a [`map_body`](../guides/extending.md) hook.

- **A value must be unique** - give the field a fresh value in a [`before_call`](../guides/extending.md#advanced-request-modification) hook.

### `low_valid_rate`

```
Low valid-input rate: 1 operation accepted few of the requests sent to it, leaving the logic behind them untested

  - GET /orders/{orderId} (fuzzing): 10% accepted (1/10, 9 not found)

💡 Most requests addressed resources that do not exist; provide identifiers via examples or a dictionary
```

**Trigger**: An operation received at least 10 positive requests in a phase, accepted at least one of them, and accepted fewer than 20%. The rate is reported per phase, since an operation can be reachable from a schema example and not from generated data. Below 10 requests the share accepted is noise rather than a rate, so nothing is reported.

An operation where almost every request is turned away has exercised the request parser and little behind it, and nothing else in the output says so - the run still reports the same case count and passes. Other warnings cover the extreme: [`missing_test_data`](#missing_test_data), [`validation_mismatch`](#validation_mismatch) and [`state_conflict`](#state_conflict) fire when *every* request was rejected, and this one covers the middle ground they leave silent.

The counts distinguish three causes, which need different fixes:

- **Not found** - the requests were well-formed but addressed resources that do not exist. Provide real identifiers through `parameters` in an `[[operations]]` section, schema examples, or a [fuzz dictionary](../guides/fuzz-dictionary.md). For gRPC and SOAP, set them in a [`map_body`](../guides/extending.md) hook, or `before_call` for gRPC coverage cases.
- **Conflicts** - the requests were well-formed but clashed with the current state of a resource (`409`), usually a value that must be unique and that Schemathesis had already sent in an earlier case. Neither the schema nor the data is at fault. If the conflicts hide logic you need tested, a [`before_call`](hooks.md) hook can give unique fields fresh values.
- **Rejected** - the API refused the data itself, so the schema is likely missing constraints the API enforces.

Authentication failures, rate limiting (`429`), and server errors are excluded from the rate, since none says anything about whether the data was acceptable. If many requests are rate-limited, set [`rate-limit`](configuration.md#rate-limit) so they get responses.

For GraphQL, the status code does not show this, so a request counts as accepted when the response has `data` and no `errors`.

This warning is **opt-in**: it is not displayed unless you enable it by name.

```bash
schemathesis run ... --warnings low_valid_rate
```

```toml
[warnings]
display = ["low_valid_rate"]

[warnings.low_valid_rate]
threshold = 0.5
```

## Configuring Warnings

By default, all warnings are enabled. You can disable them entirely or enable only a subset via the CLI or your config file:

=== "CLI"

    ```bash
    # Disable all warnings
    schemathesis run ... --warnings=off
    # Emit only `validation_mismatch`
    schemathesis run ... --warnings=validation_mismatch
    ```

=== "Config File"

    ```toml
    # Disable all warnings
    warnings = false
    ```

    ```toml
    # Emit only `validation_mismatch`
    warnings = ["validation_mismatch"]
    ```

### Advanced Configuration

For more control, use the object format to display warnings while making specific ones cause test failure:

```toml
[warnings]
# Control which warnings to display
display = ["missing_auth", "missing_test_data", "validation_mismatch", "state_conflict"]
# Make specific warnings fail the test suite (exit code 1)
fail-on = ["validation_mismatch"]
```

Set `fail-on = true` to fail on all displayed warnings:

```toml
[warnings]
fail-on = true  # Fail on any warning
```

When `fail-on` is configured, Schemathesis will exit with code 1 if any of the specified warnings are encountered, even if all checks pass. This is useful for CI/CD pipelines that should fail when configuration or test data issues are detected.

See [Configuration Reference](configuration.md#warnings) for complete details.
