# Changelog

## [Unreleased](https://github.com/schemathesis/schemathesis/compare/v4.36.5...HEAD) - TBD

### :rocket: Added

- Testing SOAP 1.1 and 1.2 services described by WSDL 1.1, with the `soap` extra or Docker images.
- `use_after_free`, `ensure_resource_availability` and `object_level_authorization` checks in `st fuzz`.
- Names of affected operations for each entry in the JSON report's `errors`.
- `state_conflict` warning for operations that never succeed and mostly return conflicts, like `409`.
- `ctx.fail_run` for extensions to fail a run, with reasons in the JSON report's `exit_reasons`. [#6564](https://github.com/schemathesis/schemathesis/issues/6564)
- Replaying requests that make the server drop the connection, with `st replay`.

### :wrench: Changed

- Order of coverage phase requests, so an operation may report a different failure first.
- Coverage phase to keep testing an operation when a rejected valid request reveals what the API expects.

### :bug: Fixed

#### Schema loading

- Traceback on unreadable schema files.
- Traceback ending the whole run when a `$ref` points to malformed YAML or JSON.
- Traceback on schema files with invalid YAML mappings, like a list used as a key.
- Runtime error on parameters with both `schema` and `content: null`.
- Runtime error on API keys with a non-string `name` in security schemes, like `name: [X-Key]`.
- Local files read and sent to the API via `$ref` in schemas loaded over HTTP.
- Traceback on YAML values that do not match their explicit tag, like `!!int x`.
- Runtime error on YAML values with an explicit `!!timestamp` tag.
- Internal error during automatic sign-up caused by `nullable` or `$ref` credentials schemas.
- Valid JSON files rejected when referenced via `$ref`, e.g. with escaped emoji.
- Traceback ending the run on API keys or Open API 3 parameters with `in: body`.
- Traceback ending the whole run on malformed URLs in `servers`, like `http://[::1/`.
- Automatic sign-up failing on invalid body schemas, like the same name listed twice in `required`.
- Runs ending without a summary when a custom format fails during automatic sign-up.
- Runs aborted by automatic sign-up when the sign-up path has parameters, like `/organizations/{id}/users`.
- Runs ending with an internal error on malformed parameters, `consumes`, `operationId` or `null` operations.
- Single-line GraphQL definitions in files like `schema.txt` or `schema.yaml` rejected as invalid Open API.
- Misleading GraphQL error for malformed YAML and JSON schema files.
- Custom headers, cookies and client certificates sent to other hosts when the schema URL redirects there.
- Unquoted times in YAML documents read as numbers, like `750` for `12:30`.

#### Data generation

- Aborted runs, errors and missing test cases on schemas containing lone Unicode surrogates.
- Runtime error in the coverage phase on Python dates and times in `from_dict` schemas.
- Hangs and `Failed Health Check` errors on strings with `pattern` and `minLength` above 5000.
- Fuzzing phase ending after about 30 requests on operations with varied XML responses.
- `Cannot generate test data` errors after the API rejects an enum value inside a nested object.
- Runtime error on `examples` entries whose `$ref` points to a number or `null`.
- Fuzzing trying a known resource, like the authenticated user, in only one operation.
- Missing coverage-phase test cases on operations where generation fails partway, like on unknown GraphQL scalars.
- Startup hangs on schemas where many `oneOf`, `anyOf` or `allOf` branches refer to the same schemas.
- Runtime error on Swagger 2.0 responses where `examples` is `null` or a list.
- `Failed Health Check` or no test cases for fields with both `format` and `minLength` or `maxLength`.
- Runtime error in the examples phase on schemas with a boolean `required`, like `required: true`.
- gRPC errors that do not name the message and field with contradictory validation rules.
- Invalid or missing positive coverage-phase cases for schemas with `unevaluatedProperties` or `unevaluatedItems`.
- Schema errors on patterns with the `\p{Cc}` control character class, like `^[^\p{Cc}]+$`.
- Schema errors on gRPC fields with `max_bytes` below 4 or zero `max_len`, `max_items` or `max_pairs`.
- Runs hanging while collecting examples from nested or recursive `oneOf`, `anyOf` and `allOf` schemas.
- Generators registered with `schemathesis.openapi.format` ignored for `regex`, `json-pointer` and `relative-json-pointer`.
- Missing boundary-length strings in the coverage phase for patterns with lookaheads, like `^(?=.*\d).{8,}$`.
- `Cannot generate test data` errors on gRPC strings combining `max_bytes` with `uuid`, `pattern` or `prefix`.
- Coverage phase hanging or missing boundary-length strings for patterns with groups of different lengths, like `^([a-z]|%[0-9]{2})*$`.
- Invalid bodies in positive coverage-phase cases when the body schema accepts nothing.
- `Failed Health Check` errors or skipped operations on schemas with many required properties or array items.
- `Unsupported type: 'Binary'` errors on `oneOf` with `$ref` branches containing `format: binary`.
- Numbers and booleans in `enum` or `const` ignored for header and cookie parameters without `type`.
- Coverage phase skipping blank numeric parameters, like `?limit=`, depending on which operation runs first.
- Valid parameter values in negative coverage-phase test cases, like `0` for an array of integers.
- Runtime error on response examples containing lone Unicode surrogates.

#### Negative testing

- Operations with failures reported as skipped in negative mode when a hook drops generated values.
- Header changes in `before_call`, `map_*` and `flatmap_*` hooks ignored for headers set via `--header` or config.
- Hangs and exhausted memory in negative testing when many schemas refer to each other.
- `filter_too_much` errors and always-empty request bodies for `application/x-www-form-urlencoded` with a `string` schema.
- `filter_too_much` errors in negative mode for form bodies whose fields accept any text.
- Operations skipped in negative mode when a hook drops one of several parameter locations.
- Valid parameter values in negative fuzzing-phase test cases, like lists for nullable query strings.
- `filter_too_much` errors in negative mode for parameters that accept any text.
- `filter_too_much` errors in negative mode for XML request bodies with a `string` schema.
- Required headers set by hooks missing from a coverage-phase request when their value is invalid.

#### Request serialization

- XML names, attributes and namespaces ignored under `allOf`, `anyOf`, `oneOf` and for `nullable` schemas.
- Swagger 2.0 header arrays joined by commas regardless of `collectionFormat` in the coverage phase.
- Runtime error on query parameters passed to `case.call` as pairs or bytes.
- Query string of the base URL missing from requests to WSGI apps in GraphQL tests.
- Runtime error on booleans and numbers in `cookies` passed to `case.call`.
- Runtime errors and wrong signatures with `requests` auth that signs request bodies for WSGI apps.
- `params` of a `requests.Session` ignored in `case.call` for ASGI and WSGI apps.
- Runtime errors and wrong `Content-Type` for `data` in multipart `case.call` requests to WSGI apps.
- XML names, attributes and text nodes declared under `prefixItems` ignored in request bodies.
- Credentials sent by `case.call(auth=None)` and `case.call_and_validate(auth=None)`.
- Unreadable or empty `files` and form `data` in `case.call` for operations declaring other media types.
- `Cookie` headers replacing declared cookies, or missing from requests to WSGI apps.
- Runtime error on `Decimal` examples, defaults and enum values in JSON bodies of `from_dict` schemas.
- Runtime error on `files` passed to `case.call` for WSGI apps.
- Object values lost and `encoding` ignored in `application/x-www-form-urlencoded` forms behind `$ref` to `allOf` with `$ref`.
- Runtime error on `requests` auth objects passed as `auth` to `case.call` for WSGI apps.
- Generated cookie values with `%XX` sent unencoded, e.g. `a%3Bb` read by servers as `a;b`.
- Booleans sent as `True` and missing `null` values in undeclared `application/x-www-form-urlencoded` bodies.
- Runtime error on `Decimal` values in JSON bodies set via `Case(body=...)` or hooks.
- Wrong `Content-Type` for `json` in `case.call` on operations with form, text or XML bodies.
- Swagger 2.0 `formData` arrays sent as repeated keys regardless of `collectionFormat`.

#### Checks and response validation

- False positive `negative_data_rejection` for Swagger 2.0 arrays of arrays in path and header parameters.
- False positive `negative_data_rejection` for arrays and objects in path parameters.
- Missed `negative_data_rejection` failures for path parameters next to an array in the same path.
- Missed `negative_data_rejection` failures for too short percent-encoded, `label` and `matrix` path values.
- False positive `negative_data_rejection` for blank nullable header and cookie parameters with `minLength: 1`.
- False positive `negative_data_rejection` for `null` in nullable path parameters.
- False positive `positive_data_acceptance` and `negative_data_rejection` for XML strings with control characters or line breaks.
- False positive `negative_data_rejection` and `positive_data_acceptance` for nulls sent as `null` text in XML bodies.
- False positive `negative_data_rejection` for path parameters that accept both integers and booleans.
- False positive `ignored_auth` for API keys passed to `case.call_and_validate` as a query string.
- False positive `response_headers_conformance` for Open API 3.1 headers with `prefixItems`.
- Missed `negative_data_rejection` and `positive_data_acceptance` failures for parameters with `prefixItems`.
- False positive `negative_data_rejection` and `missing_required_header` for Open API 3 `Accept` and `Content-Type` header parameters.
- False positive `missing_required_header` when a `before_call` hook sets the header.
- False positive `negative_data_rejection` and `missing_required_header` for `User-Agent` or `Accept-Encoding` headers that were still sent.
- In-place hook edits of `case.body`, `case.query` or `case.path_parameters` leaking into later coverage cases.
- False positive `negative_data_rejection` for header and cookie parameters without `type` in the coverage phase.
- Internal error ending the whole run on malformed response headers or schemas, like `headers: null`.
- False positive and missed `response_headers_conformance` failures for lists like `1, 2` and repeated headers.
- Internal error on Open API 3.1 response schemas with a `type` list under `anyOf` or `oneOf`.
- False positive `response_schema_conformance` and `positive_data_acceptance` for patterns with Unicode properties like `\p{L}`.
- Runtime error on GraphQL responses with malformed `errors`, like a list of strings.
- False positive and missed `negative_data_rejection` failures for object fields in `application/x-www-form-urlencoded` bodies.
- False positive `negative_data_rejection` for boolean and number `multipart/form-data` fields sent as `yes` or `05`.
- Runtime error in `ignored_auth` and `object_level_authorization` for WSGI apps passed via `--app`.
- Runtime error on array parameters or response headers with a list of schemas under `items`.
- False positive `positive_data_acceptance` and `negative_data_rejection` for `410` responses to requests for deleted resources.
- False positive `missing_required_header` and `unsupported_method` for `410` responses to generated identifiers.
- Missed `ensure_resource_availability` failures for created resources that respond with `410`.
- Stopped runs and tracebacks on JSON responses or schemas nested too deeply for Python.
- False positive `positive_data_acceptance` for non-ASCII property names in XML bodies.
- False positive `negative_data_rejection` and `ignored_auth` with a login in the URL or netrc.
- False positive `negative_data_rejection` for omitted or invalid cookies when the session has valid ones.
- False positive `negative_data_rejection` for omitted `Content-Type` headers that were still sent with JSON and form bodies.
- False positive `negative_data_rejection` for omitted query parameters or credentials when the session has valid ones.
- Missed `negative_data_rejection` failures for arrays and objects in query parameters.
- False positive `negative_data_rejection` for omitted required headers that the session still sends.
- False positive `negative_data_rejection` and `positive_data_acceptance` for array cookies.
- Missed and false `negative_data_rejection` failures for object query parameters that declare members in `allOf`.
- False positive `positive_data_acceptance` for array cookies that servers read as a single item.
- False positive `negative_data_rejection` for invalid `Authorization` headers replaced by a login in the session.
- False positive `ignored_auth` for credentials kept in a session or test client.
- Missed `missing_required_header` failures for headers from config or auth when a hook adds another header.
- Runtime error on response schemas with lone surrogates in `enum` or `const`.
- False positive `ignored_auth` for valid credentials set by hooks or passed through links.
- False positive `ignored_auth` for valid credentials passed to a call when Schemathesis generates the same value.
- False failures in `st fuzz` on valid responses larger than 1 MiB.
- Missed `negative_data_rejection` failures for omitted required query parameters declared with `anyOf` or `oneOf`.
- False positive `negative_data_rejection` for query objects whose required members are objects.
- False positive `negative_data_rejection` for Swagger 2.0 `Authorization` header parameters with `requests` auth.
- False positive `ignored_auth` for configured credentials that the schema does not declare.
- False positive `negative_data_rejection` for invalid header values replaced by the session's valid ones.
- False positive `ignored_auth` when a hook changes a header set via `--header` or config.
- False positive `negative_data_rejection` for repeated members of query objects when one value is valid.
- False positive `negative_data_rejection` for `application/x-www-form-urlencoded` bodies with array fields.
- False positive `negative_data_rejection` for `414` responses to long URLs. [#6877](https://github.com/schemathesis/schemathesis/issues/6877)
- Missed `negative_data_rejection` failures in the coverage phase for operations with several query parameters.
- Runtime error on JSON response headers with lone surrogates, like `"\ud800"`.
- Runtime error on malformed response header schemas.
- False positive `negative_data_rejection` for unknown headers or cookies sent next to numeric ones.
- False or missed `negative_data_rejection` failures for headers set in another letter case than the schema.
- Generated headers like `User-Agent` replaced by client defaults for ASGI apps and plain `requests.Session`.
- False positive `response_headers_conformance` for headers declared with `nullable`, `enum`, `allOf`, `anyOf` or `oneOf`.
- False positive `negative_data_rejection` for cookie arrays of strings that servers read as a single item.
- Missed `negative_data_rejection` and `positive_data_acceptance` failures for JSON-encoded arrays in header and path parameters.
- Missing `missing_deserializer` warning for XML responses that go unvalidated.
- False positive `content_type_conformance` and `response_schema_conformance` for responses without a body, like `204`.

#### Links and stateful testing

- Array parameters sent as text, like `a,b`, by links that put them in request bodies.
- Links never followed when `#regex:` extracts from a non-string request parameter.
- Read-only fields inside objects that inferred links send in request bodies.
- Hangs when values from earlier responses fill request bodies with thousands of nested identifiers.
- Missing or wrong inferred links for operations that declare several successful responses with bodies.
- Path values from links with `%XX` sent decoded, e.g. `a%41` as `aA`.
- Linked values rarely sent in stateful tests that wait out `429` responses.
- `st replay` reporting failures as fixed for linked path values with `/` or `?`.
- Runtime error in stateful tests on Open API links with lone surrogates in `parameters`.
- Inferred links ignoring fields of response examples when the response schema declares none.
- `st replay` failing to send requests with link values that headers cannot hold.
- `st replay` marking failures as fixed after replacing generated request values with linked ones.
- Stateful-only runs using only the first user when the WFC auth document lists several.
- `st replay` marking failures as fixed after requesting another list item for IDs like `a b`.
- No Open API links followed in stateful tests when any path has an unresolvable `$ref`.
- Traceback ending the whole run on response schemas with a non-string `$ref`, like `$ref: null`.
- Generated or outdated items added to lists that links take from responses.
- Runtime and network errors from link values that headers cannot hold, like line breaks.
- Internal error on malformed Open API links, like `links` given as a list.
- `$request.path` values in links sent percent-encoded in queries, headers, cookies and bodies.
- `No progress can be made` error in stateful tests when some links or GraphQL IDs can never be used.
- Stateful phase ending early when data for one GraphQL or gRPC operation cannot be generated.
- Runtime error on links that reuse array path or query parameters.
- Hook and check errors missing from stateful test results when they do not repeat.
- Request bodies without required fields when links set values in lists or optional objects.
- Failures not reported when links send valid arrays as text, like `1,2`.
- Stateful phase sending almost no requests to APIs with thousands of links between operations.

#### Error feedback

- Error feedback ignoring Jackson errors from APIs that expect dates like `31-12-2026`.
- Error feedback ignoring plain-text Jackson errors and `date-time` fields that refuse a time zone.
- Keywords next to `$ref` ignored in bodies, parameters, examples, dictionaries and links (Open API 3.1+).
- `Cannot generate test data` for `discriminator` branches that declare their value behind another `$ref`.
- Error feedback unused by the remaining coverage cases of the same operation.
- Error feedback ignoring zod errors for dates, durations, IP addresses, hostnames, GUIDs and Base64 strings.
- Error feedback ignoring bounds that spell out zero, like `must be greater than zero`.

#### Reports and reproduction commands

- JSON report showing a running phase as skipped when a custom event handler fails.
- Missing failures, summary and report paths in the terminal when a custom event handler fails.
- Unmasked secrets in reproduce commands when query or form data is a list of pairs.
- Unmasked secrets in reproduce commands when a raw query has percent-encoded names.
- Unmasked secrets in output and reports when query strings, headers or cookies contain JSON.
- Unmasked auth headers and internal details shown for errors that do not repeat, like a single timeout.
- Crash files deleted by later runs that did not repeat the failed check.
- GraphQL operations not found by `st replay` when root types have custom names, like `RootQuery`.
- Shell injection in reproduce commands and WFC scripts via crafted methods or paths in schemas.
- Outdated wording like `422 Unprocessable Entity` in `ignored_auth` and schema loading errors before Python 3.13.
- Wrong request in errors, reports and `st replay` when the server drops a check's request.
- Useless reproduce commands flooding the output when an ASGI application fails to start.
- Werkzeug `Authorization` passed as `auth` to `case.call` missing from reproduce commands of failed checks.
- Flask or Werkzeug clients passed as `session` logged out by generated cookies.
- HTML report showing `Stopped by user` when a custom event handler fails mid-run.
- Invalid requests shown for failures that valid requests also cause, with `--continue-on-failure`.
- Hidden test failures under `pytest -n` when Allure reports are enabled without the `allure` extra.
- Missing failures in Allure and JUnit reports under `pytest -n` when one test fails in different ways.
- `No issues found` or `Warnings fail the run` shown for runs failed by an extension. [#6564](https://github.com/schemathesis/schemathesis/issues/6564)
- `Errored` in the HTML report of runs stopped with Ctrl-C while the schema loads.
- Missing timeline in HTML reports of runs that finish within milliseconds on Windows.
- Broken `curl` commands for long values with non-printable characters.
- `curl` commands sending `User-Agent`, `Accept` or `Content-Type` headers that the failed request did not have.
- `params` and `cookies` of `case.call`, and session `params`, missing from reproduce commands.
- Server crashes blamed on the request after the crashing one, or reported without any request.
- Generated login cookies sent despite a login kept in the session or test client.
- Unmasked secrets in NDJSON reports and pytest output when query is a list of pairs or a string.
- Unmasked secrets in crash files and NDJSON reports for Open API 3.2 `in: querystring` parameters.
- Wrong generation mode in reports for authentication probes with parameters changed by hooks.
- Traceback on report paths in directories without access on Python 3.13 and older.
- `success` scan status in GitLab reports of runs cut short by an error or Ctrl-C.
- Missing failures in Allure reports when pytest tests send the same request but fail differently.
- Exceptions of other requests reported for in-process Flask apps tested with multiple workers.
- Cookies missing from requests to WSGI apps when `base_url` or `Host` names another host.
- Allure severity showing a milder later failure for operations that also have a server error.
- Missing report files for pytest sessions cut short before the first test result.
- Error tracebacks growing with every request after a failed ASGI application startup.
- Internal error or incomplete crash files when hooks set `case.query` to a string or pairs.
- Internal errors and false failures when `case.cookies`, `case.headers` or `case.query` is set to `None`.
- Reproduction commands for `HEAD` requests hanging or failing in curl.
- Internal error on failed requests with IDs taken from filtered lists, like `?fields=a,b`.

#### Python API

- `AttributeError` on `werkzeug.Client` or Flask test clients passed as `session` to `case.call` or `case.call_and_validate`.
- Headers passed to `case.call` replaced by session headers spelled in another letter case.
- Requests to operations filtered out by `schema.include` or `schema.exclude` when the config has `[[operations]]`.
- Session headers missing from the reproduce command when `case.call` fails to get a response.
- Runtime error when a `before_call` hook sets `headers`, `params` or `cookies` in `kwargs`.
- Filters of schemas returned from fixtures ignored by `schemathesis.pytest.from_fixture`.

#### `st fuzz`

- Known failures reported as new in `st fuzz` when the baseline is set under `[[project]]`.
- Runtime errors in `st fuzz` when hooks suggest values with `context.suggest`.
- Unreported failures and test cases in `st fuzz` when a scenario ends early.
- Failures that need earlier requests reported by `st fuzz` without them and replayed as fixed.
- Unreported failures and test cases in `st fuzz` runs stopped with Ctrl-C.
- `st fuzz` ending without a report when a custom format calls `sys.exit()`.
- `st fuzz` using only the first user when the WFC auth document lists several.
- `st fuzz` deleting resources that existed before the run.
- Internal error and missing WFC report in `st fuzz` runs with failures.
- `max-time` under `[project.fuzz]` ignored by `st fuzz`.
- `setup` hooks skipped in `st fuzz` when `--max-time` runs out before testing starts.
- `--origin` rejected by `st fuzz`.
- Sporadic runtime error in `st fuzz` with multiple workers when hooks call `context.suggest`.
- `warnings` under `[[project]]` ignored by `st fuzz`.

#### CLI and configuration

- Fuzzing phase shown as an error without details after several distinct failures in one operation.
- Failures missed, or runs hanging, when the tested application or a custom check calls `sys.exit()`.
- `st replay` not reaching the server after runs with `--origin` or the `origin` setting.
- `--max-time` overrun by waits for `Retry-After` with `--rate-limit=auto`.
- Configured credentials sent to other hosts listed in `servers` of an operation or path.
- Runs ending early when a crashed server takes a second or longer to restart.
- Sporadic `[Errno 11] Resource temporarily unavailable` errors in the Alpine Docker image.
- Ctrl-C sometimes ignored while `st run` or `st fuzz` prepares to send requests.
- `--include-by` and `--exclude-by` misreading `!=` expressions whose value contains `==`.
- `key values mismatch` errors when `request-cert` overrides a certificate configured with a separate key.
- Project `warnings` settings like `fail-on` lost for operations with their own `warnings` list or table.
- Configured credentials replacing invalid `Authorization` or differently spelled API key headers in negative tests.
- Sporadic runtime error on 401 responses when using `cache_by_key` auth with multiple workers.
- Credentials of two WFC users in one request repeated after a `401` response.
- `st replay` marking GraphQL failures as fixed when a 200 response reports rejected credentials.
- `st replay` marking failures as fixed for multipart, binary and Open API 3.2 `in: querystring` requests.
- Expired tokens never refreshed when GraphQL servers report `UNAUTHENTICATED` in a 200 response.
- Random credentials for alternative security schemes sent next to `auth` or a session login.
- Rejected WFC logins when the auth file has `payloadUserPwd` but no `contentType`.
- `--max-time` overrun by probes, logins, dictionaries, cache replays, checks, external examples, rate limits and retries.
- Hang at exit after Ctrl-C while an in-process ASGI application starts.
- Runs of ASGI applications sometimes hanging at exit after pressing Ctrl-C twice.
- `teardown` hooks running before the last request finishes when Ctrl-C interrupts a starting phase.
- Sporadic `KeyError` runtime errors with multiple workers on free-threaded Python.
- `st replay` marking failures as fixed for delimited arrays, `allowReserved` and `style: cookie` parameters.
- Operations stuck on a refused user when the WFC auth document lists several users.
- Runtime errors or missing credentials with configured auth when a hook sets `case.query` to a string or pairs.
- Random credentials in requests meant to have none after a WFC user is refused.
- Coverage phase staying on a refused user when the WFC auth document lists several.
- Traceback or misleading output for baseline, WFC auth and `st replay` paths in inaccessible directories.
- Errors on unquoted dates, times, `yes` or `no` in WFC auth files, like `password: 2024-01-15`.
- `low_valid_rate` warning advising examples or a dictionary, which have no effect on gRPC requests.
- `Missing test data` warning blaming operations that create data when linked requests get no `404`.
- `st replay` deleting crash files after a `404` from a wrong base URL or another service.
- `st replay` marking failures as fixed after inconclusive responses, like `429`.
- `st replay` marking failures as fixed when a check skips the new response.
- `st replay` never marking `missing_required_header` failures as fixed after a `401` or `403`.
- Repeated logins and unrecovered `401` responses after an auth token expires during a run.
- `--warnings=on` and project or operation `warnings` ignored when a broader setting limits or disables warnings.
- `fail-on = true` ignoring the `low_valid_rate` warning enabled with `--warnings` or under `[[project]]`.
- Extra `[auth.dynamic.openapi]` logins when workers start together on free-threaded Python.
- `${VAR}` placeholders left unsubstituted in some settings, like `[checks.<name>]`, `[generation]` and operation filters.
- Unreported failures and test cases in `st run` runs stopped with Ctrl-C.
- `Failed to load configuration file from None` shown for an unreadable `schemathesis.toml` in the current directory.
- `[parameters]` not reaching body fields with names like `foo:bar` or `@odata.type`.
- Missing `running without cache` message for unreadable cache directories on Python 3.14+.
- `st replay` marking failures as fixed after sign-in redirects or undocumented responses.
- Internal error on TLS failures mid-response and `requests` exceptions raised in hooks with plain text.
- `--request-cert-key` rejected when placed before `--request-cert` or when the config file sets the certificate.

### :racing_car: Performance

- Up to 4% faster fuzzing in negative mode.
- Up to 2% faster test runs in environments without proxies, custom CA bundles or netrc files.
- Up to 25% faster fuzzing of APIs whose operations reuse values from earlier responses.
- Up to 2.5x faster coverage phase on operations with hundreds of parameters.
- Lower memory use and no long wait before requests in the coverage phase on operations with thousands of test cases.
- Up to 6x faster, lower-memory negative testing of request bodies with many nested objects.
- Up to 30x faster negative testing of objects with many required properties.
- Up to 2x faster startup on large schemas with many nested request body fields.
- Up to 20% faster stateful testing when earlier responses provide thousands of reusable values.
- Up to 1.7x faster processing of responses where many list items break the schema.
- Up to 2% faster fuzzing of GraphQL APIs.
- Up to 1.4x faster adding of inferred links on very large schemas.
- Up to 8% faster fuzzing of APIs where many responses fail checks.
- Up to 2x faster short runs in directories without a `.hypothesis` cache, like in CI.

## [4.36.5](https://github.com/schemathesis/schemathesis/compare/v4.36.4...v4.36.5) - 2026-12-22

### :bug: Fixed

- Incorrectly rounded durations in HTML reports. [#6493](https://github.com/schemathesis/schemathesis/issues/6493)
- Unsupported regex patterns warning and pattern-violating values for `pattern` with surrogate escapes like `\uD800`.
- Errors for removed Schemathesis 3 CLI options and Python functions not naming their replacement.
- `--seed` runs sending different requests when the API lists a collection in a different order each time.

## [4.36.4](https://github.com/schemathesis/schemathesis/compare/v4.36.3...v4.36.4) - 2026-12-19

### :bug: Fixed

- False positive `negative_data_rejection` in stateful tests when links pass numbers to `string` parameters.

## [4.36.3](https://github.com/schemathesis/schemathesis/compare/v4.36.2...v4.36.3) - 2026-12-17

### :bug: Fixed

- False positive `unsupported_method` when a templated path with a typed parameter declares the method.
- Internal error during link inference on response strings or `Location` headers like `http://[`.

## [4.36.2](https://github.com/schemathesis/schemathesis/compare/v4.36.1...v4.36.2) - 2026-12-16

### :bug: Fixed

- Internal error on Server-Sent Events responses with urllib3 older than 2.2.

## [4.36.1](https://github.com/schemathesis/schemathesis/compare/v4.36.0...v4.36.1) - 2026-12-14

### :rocket: Added

- `auth=None` in `ctx.send` for sending a request without the run's credentials.

### :wrench: Changed

- `ignored_auth` failures showing the response with credentials beside the one without.

### :bug: Fixed

- Internal error for `from-operation` dictionaries pointing under a list, boolean or number path item.
- Internal error during XML serialization of arrays whose `items` is a list or boolean.
- Internal error in WSGI calls for headers set to `None`.
- Internal error for `uniqueItems` arrays of `number` items whose bounds no float fits between.
- Internal error on array or object header values set on a case.
- Invalid positive values for Open API 2.0 and 3.0 `number` schemas with `not: {multipleOf}` and bounds no float fits between.
- Broken request URLs for negative path values that are arrays or objects containing `?` or `#`.
- False `Unbound prefix` error and malformed XML for bodies with an empty `xml.prefix`.

## [4.36.0](https://github.com/schemathesis/schemathesis/compare/v4.35.3...v4.36.0) - 2026-12-14

### :rocket: Added

- Configuration in `pyproject.toml` under `[tool.schemathesis]`.
- Instances of class-based checks in `call_and_validate` and `validate_response`, e.g. `checks=[MyCheck(limit=5)]`.
- `label` argument for `ctx.send`, naming the request in failure output.
- Coverage phase probes for server errors on an `Accept` header naming a media type the operation does not produce.
- Internal error files with environment details and traceback for bug reports.
- Error feedback from more frameworks and validators:
  - serde, `validator` and `garde` errors in axum and actix-web APIs.
  - kin-openapi request validation errors, as sent by oapi-codegen middlewares.
  - Go `encoding/json` decoding errors and Echo's `message` envelope.
  - zod 4 validation errors, including Hono's `zValidator` responses.
  - Ecto changeset and dry-validation messages.

### :wrench: Changed

- Separate server errors per crash a response's Python or Java stack trace or `exception` field names.

### :bug: Fixed

#### Schema loading

- Raw traceback at load for malformed documents: `paths` not an object, non-string `operationId`, `security` not a list.
- Raw traceback on malformed security schemes, e.g. `null` or a non-string `in` or `scheme`.
- Raw traceback at load for malformed response schemas: `properties`, `type`, `allOf` branches, non-string `$ref`.
- Raw traceback for parameters whose `content` media type has a non-object `schema`, e.g. `null`.
- Raw traceback or unsatisfiable generation for parameters with a non-string `name`, e.g. `true`.

#### Negative testing

- False positive `negative_data_rejection` for array, object and exploded query object parameters a server reads as valid.
- False positive `negative_data_rejection` for coverage-phase `format`, `pattern` and `not` values a server reads as valid.
- False positive `negative_data_rejection` for parameters with length limits and no `type`, or a string union `type`.
- False positive `negative_data_rejection` for integer `enum` or `const` with whole floats.
- False positive `negative_data_rejection` for `multipleOf`, `minimum` and `maximum` beyond 2^53.
- Missed `negative_data_rejection` failures for missing, empty or malformed array and object headers and cookies.
- Missed `negative_data_rejection` failures for missing or retyped required query objects and invalid `form` or `deepObject` members.
- `RecursionError` during negative data generation for schemas whose `$ref` chain refers back to itself.
- `Unsupported type: 'Binary'` error for `format: binary` with `not`, e.g. negative numeric path parameters.

#### Data generation

- Spurious `Failed to generate test cases` error for some arrays with `contains` and `allOf` schemas with a `$ref`.
- `Cannot generate an array with N demanded elements` error for unsatisfiable `uniqueItems` with `minContains`.
- False schema error for `uniqueItems` arrays whose `prefixItems` already meet `contains`.
- Runtime error for recursive arrays with `maxItems` whose `items` no value can satisfy.
- Invalid positive values for `oneOf` or `not` around strings with `pattern` and `maxLength` or `minLength`.
- Internal error for form body properties whose `anyOf` or `oneOf` branches are all `type: null`.

#### Coverage phase

- Internal error for Open API 3.0 unknown keywords holding `allOf`, `anyOf` or `oneOf` data.
- Internal error for `multipleOf` with `minimum` or `maximum` at the largest float.
- Invalid values for objects requiring a property whose schema is `not: {}`.
- Invalid positive arrays for `contains` with `maxContains` and a `$ref` inside `contains`.

#### Request serialization

- Objects and nested arrays in query parameters sent as their keys or Python text.
- Cookie values, including array and object items, with `;`, spaces or quotes sent unencoded.
- Multipart field names with `\` reaching the server altered or without a name.
- Malformed XML request bodies when namespace URIs contain ampersands.
- Crash in WSGI tests on cookies set to `None`.

#### Links and stateful testing

- False positive `positive_data_acceptance` when a link provides a parameter or body the schema rejects.
- Open API links rejected as invalid for embedded `{$response.body}` expressions, a literal `#` or dotted names like `query.filter.name`.
- Inferred links never passing a whole response body, such as a bare string ID.
- Internal error during stateful link inference caused by an unresolvable `$ref` in a response schema.
- Internal error in stateful testing for path items whose `parameters` is not a list.

#### Responses, reports and reproduction commands

- Repeated headers like `Set-Cookie` merged in `httpx` and `httpx2` responses or missing from HAR reports.
- `HTTP/` prefix in `http_version` of `httpx` and `httpx2` responses, doubled in HAR reports.
- Invalid VCR cassettes for quotes in response charsets, header names or check failure titles.
- Malformed or empty JUnit XML reports when an operation path contains characters that XML does not allow.
- Missing responses and reproduction commands for `ctx.send` requests in failure output, e.g. from `call_and_validate`.
- Reproduction commands sending a file instead of request bodies starting with `@`.
- Broken reproduction commands in fish for headers and bodies containing backslashes.
- Unmasked form and multipart fields like `password` and `requests` auth credentials in reproduction commands and reports.

#### Error feedback

- Ignored marshmallow `Unknown field.` rejections and Fastify type errors like `body/age must be integer`.
- Misplaced django-ninja body fields and ignored Pydantic email errors.
- Misread ASP.NET JSON conversion errors and FluentValidation length ranges.

#### CLI and configuration

- Crash on zero or negative rate limits, e.g. `--rate-limit=0/s`.
- Out-of-range or float values like `request-timeout = 0`, `workers = 2.0` or `request-retries = 2.0` accepted or crashing.
- Crash in `st fuzz` and unclear errors on `generation.max-examples` below 1 in configuration.
- Internal error on invalid values in `[dictionaries.<name>.parameters]`, such as TOML dates.
- Internal error or stopped run for `from-operation` dictionaries with an invalid source operation or failing `before_call` hook.
- Internal error during cache replay for operations with an invalid definition or unresolvable `$ref`.
- `st replay` not re-running class-based custom checks, reporting them as unavailable.

### :racing_car: Performance

- Up to 2x faster negative data generation on schemas with operations where nothing can be negated.
- Up to 30% faster negative data generation on schemas with `nullable: false` parameters.
- Up to 32% faster generation of objects with undeclared properties.
- Up to 27% faster generation of free-form values, such as `additionalProperties: true`.
- Up to 15x faster VCR cassette writing for JSON response bodies.

## [4.35.3](https://github.com/schemathesis/schemathesis/compare/v4.35.2...v4.35.3) - 2026-12-09

### :bug: Fixed

- `${VAR}` placeholders left unsubstituted in `[auth.wfc]` `peers`.
- Wrong encoding for Swagger 2.0 form fields when `consumes` has parameters like `charset`.
- Crash on non-string header or cookie values, e.g. `header.X-Flag = true` in `[parameters]`.
- Python spelling `True` for boolean query and path values set in `[parameters]`.
- `--phases` not re-enabling phases disabled in `schemathesis.toml`.
- `st fuzz` workers sending identical test cases with `--workers` above 1.
- False negative `negative_data_rejection` for `text/plain` bodies violating their schema, e.g. `maxLength`.
- False negative `positive_data_acceptance` for parameters whose schema references a component alias.
- Invalid values for untargeted parameters in coverage phase cases with `--mode negative`.
- Single values sent for optional form array properties with `encoding`.
- Empty values labelled negative in the coverage phase for optional query parameters with `allowEmptyValue: false`.
- Valid repeated array query parameters labelled negative in the coverage phase.
- `null` sent as text in form fields declared through `allOf`.
- Lost `deepObject` fields in urlencoded bodies whose schema uses `allOf`.
- Valid text labelled negative in the coverage phase for non-array path, header or cookie parameters with `items`.
- Form bodies ignoring their schema when the media type has parameters like `charset`.
- Excluded header characters in coverage phase header values.
- Invalid positive coverage values for `allOf` with `unevaluatedProperties` or `unevaluatedItems` in a branch.
- Valid values labelled negative in the coverage phase for Draft 4 boolean `exclusiveMinimum` across `allOf` branches.
- Inferred links sending `id` to hyphenated `-guid`, `-uuid` or `-slug` parameters.

## [4.35.2](https://github.com/schemathesis/schemathesis/compare/v4.35.1...v4.35.2) - 2026-12-07

### :bug: Fixed

- Tag filters ignoring descendant tags declared with the Open API 3.2 tag `parent` field.
- Credentials for deprecated security schemes sent when a non-deprecated alternative is configured.
- Missing schema validation of `multipart/mixed` response parts documented with `itemSchema`.
- Missing credentials for Open API 3.2 security requirements naming a scheme by URI reference.
- Reserved characters percent-encoded in query parameters declaring `allowReserved`.

## [4.35.1](https://github.com/schemathesis/schemathesis/compare/v4.35.0...v4.35.1) - 2026-12-07

### :bug: Fixed

- `${VAR}` placeholders left unsubstituted in `[dictionaries]` `values`, `from-file` paths and `[parameters]` tables or arrays.
- Internal error when loading a GraphQL schema from a server with introspection disabled.
- Misspelled `[parameters]` dictionary bindings, e.g. `{ dictionry = "users" }`, sent as literal values.
- False `ST113` GraphQL server errors for `UNAUTHENTICATED` and `FORBIDDEN` errors, hiding the authentication warning.
- Loading error for saved GraphQL introspection results in `.json` files.
- Object `[parameters]` values for path, query and header parameters sent unserialized.
- Coverage phase sending generated properties of exploded query objects set in `[parameters]`.

## [4.35.0](https://github.com/schemathesis/schemathesis/compare/v4.34.4...v4.35.0) - 2026-12-04

### :rocket: Added

- `case.generation_mode` and the `generation_mode` hook filter for telling positive from negative test cases.
- `classify_call_outcome` hook for telling business-rule refusals from validation errors by response body. [#5549](https://github.com/schemathesis/schemathesis/issues/5549)
- `schemathesis.errors.Failure` for annotating check failures in hooks and `except` blocks.
- GitLab security report via `--report gitlab`, `--report-gitlab-path` or `[reports.gitlab]`.
- TOML 1.1 syntax in configuration files, e.g. multiline inline tables with trailing commas.
- `ctx.send` for custom checks sending extra requests, shown in reports and reproduction steps.
- Coverage phase probes for server errors on a malformed `Accept` or `Content-Type` header.
- Dictionary bindings for array items of query, header and cookie parameters, e.g. `"query.ids[*]"`.

### :wrench: Changed

- `negative_data_rejection` failures to name the config for type conversion or ignored properties in a `Hint:` line.
- `--max-time` fuzzing to retry operations without a 2xx response using valid requests only.
- Coverage phase sending values from `[parameters]` dictionary bindings in valid requests.
- Fuzzing of an operation ending after 30 responses in a row with nothing new.
- `--max-time` fuzzing to spend fewer requests on operations that show nothing new.
- Warnings for operations that never accepted a valid request, below the usual thresholds.

### :bug: Fixed

- Check failure and internal frames in tracebacks of errors raised by `filter_failure` hooks.
- Only the last pattern applied when an `--include-*-regex` or `--exclude-*-regex` option is repeated.
- False positive `positive_data_acceptance` and `negative_data_rejection` for non-object `multipart/form-data` bodies.
- Path values from earlier requests reused percent-encoded in later request bodies, e.g. `6%F0%96%B8%88`.
- Hooks files loaded by path failing on `@dataclass` with `from __future__ import annotations`.
- `Missing test data` warning advising to add links that Schemathesis already infers.
- Invalid positive arrays in the coverage phase for `allOf` splitting `contains` from `minContains` or `maxContains`.
- False positive `positive_data_acceptance` for array parameters whose items contain the style delimiter.
- Extension hook methods declared with `*args` rejected as taking the wrong number of arguments.
- Misleading error for `--config-file` placed after the command.
- Tracebacks for config files that are directories or not valid UTF-8.
- False positive `positive_data_acceptance` for nullable fields in form bodies, sent as the text `null`.
- `Schema Error` in negative mode for objects requiring 32 or more string properties.
- False positive `allow_header_conformance` on `OPTIONS` answered with `405`, as in FastAPI apps.
- Constants from installed dependencies used as application constants when packages are symlinked from a cache.
- Stateful phase re-finding its own failures on every `--max-time` pass.
- Automatic sign-up losing authentication after a test logs out or deletes the account.
- Internal error with `--max-time` after a stateful pass in which no check ran.
- Stateful phase ending after a fraction of its scenarios when earlier scenarios change server responses.
- False `ignored_auth` failures and generated credentials sent alongside `-H` credentials for alternative security schemes.
- Fewer coverage phase test cases on PyPy for schemas reusing a definition.
- False positive `positive_data_acceptance` for nullable path parameters, sent as the text `null`.
- `warnings.fail-on` kinds missing from `warnings.display` neither shown nor failing the run.
- Wrong schema locations in coverage phase reports on PyPy.
- `--seed` runs sending different requests once a previous run saved a failure. [#2504](https://github.com/schemathesis/schemathesis/issues/2504)
- `generation.dictionaries` substituting values far more often than their configured `probability`.
- Fuzzing ending after a few test cases for `DELETE` operations on resources the run created.
- False positive `positive_data_acceptance` and `negative_data_rejection` for non-object `application/x-www-form-urlencoded` bodies.
- `--generation-deterministic` with `--max-time` sending the same fuzzing inputs on every pass.
- `Runtime Error: cannot unpack non-iterable generator object` on PyPy hiding data generation errors.
- `before_generate_*` hooks receiving internal wrapper objects in negative mode or with `generation.dictionaries`.
- Stateful testing that kept sending requests after reporting `API stopped responding`.
- Worker threads that kept sending requests on PyPy after a run was interrupted or closed.

### :racing_car: Performance

- Up to 30% more stateful scenarios within the same `--max-time`.
- Up to 5% faster test runs on schemas with optional object properties.
- Up to 35x faster gRPC coverage phase for messages with `bytes` length rules.

## [4.34.4](https://github.com/schemathesis/schemathesis/compare/v4.34.3...v4.34.4) - 2026-11-27

### :bug: Fixed

- False `low_valid_rate` warnings when `--generation-unique-inputs` skips duplicates sent in earlier phases. [#5577](https://github.com/schemathesis/schemathesis/issues/5577)
- Fuzzing sending a parameter `example` or one known resource id in most requests. [#4848](https://github.com/schemathesis/schemathesis/issues/4848)

## [4.34.3](https://github.com/schemathesis/schemathesis/compare/v4.34.2...v4.34.3) - 2026-11-27

### :racing_car: Performance

- Up to 1.9x more requests per second in the fuzzing phase.
- Fewer repeated requests in the stateful phase after the API keeps refusing the same request.

### :wrench: Changed

- Independently generated values for every field in fuzzing cases.

### :bug: Fixed

- `st replay` reporting a case as fixed after resending a recorded value it could not re-extract.
- `UnsupportedSchema` in negative mode for `additionalProperties` referencing a union of objects. [#6224](https://github.com/schemathesis/schemathesis/issues/6224)
- Valid-input rates in reports counting only oversized strings in the coverage phase. [#6210](https://github.com/schemathesis/schemathesis/issues/6210)
- Negative mode generating near-miss invalid values only for request bodies.
- Stateful phase skipping operations with optional filters or body fields like `groupId` as starting points. [#6223](https://github.com/schemathesis/schemathesis/issues/6223)
- `--max-time` runs with consecutive `--seed` values generating mostly the same test cases.
- Fuzzing resending an operation's known failing input every cycle under `--max-time`.
- False positive `negative_data_rejection` for file uploads and array fields in `multipart/form-data` bodies.
- `--auth-wfc` runs with several users keeping an operation on a refused user after a `403` caused by request data.
- Spring validation errors not learned from when answered as plain text or listing constraint arguments.
- `DELETE` requests in fuzzing and stateful phases removing resources that existed before the run.
- False positive `positive_data_acceptance` from application constants that break the `type` or `format` of optional values.
- Slow generation and `filter_too_much` health check on recursive schemas.
- False `Schema validation mismatch` warning when an API refuses only oversized strings. [#6210](https://github.com/schemathesis/schemathesis/issues/6210)

## [4.34.2](https://github.com/schemathesis/schemathesis/compare/v4.34.1...v4.34.2) - 2026-11-24

### :bug: Fixed

- `exclude-header-characters` ignored for negative-mode `If-Match`, `If-*-Since` and `Range` values. [#6208](https://github.com/schemathesis/schemathesis/issues/6208)

## [4.34.1](https://github.com/schemathesis/schemathesis/compare/v4.34.0...v4.34.1) - 2026-11-23

### :bug: Fixed

- False positives in `positive_data_acceptance` and `ensure_resource_availability` when reusing a captured `2.0` as an integer parameter.

## [4.34.0](https://github.com/schemathesis/schemathesis/compare/v4.33.4...v4.34.0) - 2026-11-22

### :rocket: Added

- Testing Open API 3.2 `additionalOperations` with custom methods like `COPY` or `PURGE`.
- Open API 3.2 request body examples given as `serializedValue`.
- Request bodies for `application/jsonl`, `x-ndjson` and `json-seq`, sent as one JSON record per line.
- Array bodies for `multipart/mixed` and other non-form multipart types sent as ordered parts.
- Open API 3.2 `itemSchema` for `multipart/mixed` and other non-form multipart request bodies.
- Request bodies for `text/event-stream`, sent as one event per item, including Open API 3.2 `itemSchema`.
- XML request bodies place children of `nodeType: none` objects directly in the parent element.
- Error feedback learns integer, hex and ObjectId formats from Java and MongoDB parse errors.
- `--app` option and `app` config key test Python ASGI and WSGI applications without a server.
- `from-operation` dictionaries fill from Open API and GraphQL responses, keeping parent and child IDs paired. [#5751](https://github.com/schemathesis/schemathesis/issues/5751)
- `setup` and `teardown` hooks run once around testing in `st run`, `st fuzz` and pytest.
- `@schemathesis.extension` registers a hook class with its own `[extensions.<name>]` settings.
- `schemathesis.scoped_extensions()` removes hooks, auth providers and other extensions registered inside a block.
- `hooks` config option accepts a list of modules, loaded in order.
- `generation.allow-whole-floats` config option to stop sending integers in JSON bodies as floats (`2.0`).
- `Case.reapply_auth()` refreshes expired auth tokens on cases generated earlier, honoring `refresh_interval`.

### :racing_car: Performance

- Up to 6x faster data generation for patterns with Unicode-wide classes like `[\P{M}\p{M}]`.
- Up to 13% faster negative coverage phase against fast local APIs.
- Up to 2x faster GraphQL test case generation in negative mode.

### :wrench: Changed

- `st fuzz` probes API capabilities and runs sign-up before fuzzing, like `st run`.
- One `setup` phase replaces `probing`, `schema_analysis` and `auth_bootstrap` in NDJSON reports.
- Custom `format` values in path parameters are sent as is, with `%` encoded as `%25`.
- Check failures from `call_and_validate()` and `validate_response()` are `AssertionError`s, so `except Exception` catches them.
- Output sanitization masks `Cookie` and `Set-Cookie` headers per cookie name, keeping non-sensitive cookies visible.

### :bug: Fixed

#### Schema loading

- Path parameter names containing `.`, `:`, `!` or `[` failing to load.
- Unresolvable remote references written as relative paths reported as missing files.
- `schema.app` unset in `after_load_schema` hooks for `from_asgi` and `from_wsgi` schemas.
- Open API 3.2 references to the `$self` URI, or relative to it, failing to resolve.

#### Reporting

- Reject two CLI report formats targeting the same output file.
- Crash in HAR reports when the base URL contains credentials.
- Mask sensitive parameters in `meta.raw_containers` of NDJSON reports and crash files.
- Lost or misattributed pytest report entries for stateful tests and calls to other operations.
- Missing Open API 3.2 `query` operations in the WFC report.
- WFC report faults for undeclared methods naming operations missing from `endpointIds`.
- HAR, VCR and WFC reports created or overwritten by runs refused before testing starts.
- `--report` dropping output paths set in `[reports.<format>]`.
- Record schema loading errors in JUnit reports as an errored test case.
- `HookExecutionError` in pytest reports when tests validate responses from their own HTTP client.
- `st fuzz` counting a scenario as passed when the time limit cuts its only request.
- `ModuleNotFoundError` for `allure_commons` in pytest reports when `allure-pytest` is not installed.
- Mask `apiKey` security scheme credentials in output whatever their header, query or cookie name.
- Mask credentials in `repr(case)` following `output.sanitization`, like the cURL reproduction command.
- Mask sensitive query parameters in network error messages, like the cURL reproduction command.
- Keep URL credentials out of network error messages, crash files and `st replay` output.
- `<BINARY>` shown for text responses cut mid-character by `max-recorded-payload-size`.

#### Request serialization

- Serialization error for multipart parts with `image/jpg` and other content types without a serializer.
- `multipart/form-data` array properties with non-string items sent as a single part.
- Unwrapped XML arrays naming their items after the array's own `xml.name`.
- Missing `application/octet-stream` part `Content-Type` for binary, `contentEncoding` and untyped multipart fields.
- Generated path values with `%XX` sent decoded, e.g. `a%41` as `aA` or `%e0` as `U+FFFD`.

#### Data generation

- Internal error for dictionaries bound to parameters whose schema references a shared component.
- Schema error for `pattern` with escaped `}`/`]` or classes like `[\P{M}\p{M}]`, combined with `minLength`/`maxLength`. [#6137](https://github.com/schemathesis/schemathesis/issues/6137)
- False positive `negative_data_rejection` for unmapped discriminator values under `defaultMapping`.
- Missing discriminator `mapping` values written as schema names in generated data.
- Truncated discriminator values for whole-file `$ref` branches with dotted names, like `Pet.Cat.json`.
- Keep constants from hooks files and other local modules out of generated data.

#### Coverage phase

- Skipping the valid request when an earlier case fails.
- Oversized strings that crash the server cutting off coverage cases of later operations.
- `TypeError` in the coverage phase for schemas with non-array `examples`.
- Internal error for `format` beside a `pattern` with an oversized quantifier like `^a{100000}$`.
- Missing positive values when `minLength` exceeds what an unanchored `pattern` matches. [#6085](https://github.com/schemathesis/schemathesis/issues/6085)
- False positive `positive_data_acceptance` for optional parameters whose schema admits no value. [#6085](https://github.com/schemathesis/schemathesis/issues/6085)
- Valid `oneOf` parameter values sent as negative test cases, e.g. `0` for an integer-or-string id.

#### Checks and response validation

- False positive `ignored_auth` for operations accepting OAuth 2 or OpenID Connect tokens alongside other schemes.
- False positive `ignored_auth` for credentials passed via `auth` or `session.auth`.
- Report `after_run` checks skipped when `--max-failures` or an interrupt stops `st run`.
- False positive `negative_data_rejection` for empty `multipart/mixed` array bodies.
- False positive `ensure_resource_availability` for request bodies not set by a link. [#6178](https://github.com/schemathesis/schemathesis/issues/6178)
- Internal error in `positive_data_acceptance` for rejected bodies with undeclared properties and a malformed schema. [#6118](https://github.com/schemathesis/schemathesis/issues/6118)
- `--checks` enabling `max_response_time` with a 10-second limit, or disabling a configured one.
- List failures in the same order on every run, in the CLI and `validate_response()` errors.
- Report header, body and SSE payload schema violations at the same schema path separately.

#### Inferred links

- Links filling path, query or header parameters with object or array fields, e.g. `productId: {...}`.
- Links filling `runner_id` with the id of another resource named after it, like a runner group.

#### gRPC

- Report gRPC `UNAVAILABLE` statuses from slow-to-connect servers as responses, not network errors.

#### `st replay`

- Crash files deleted or replayed against the wrong schema after a run against another API.

#### CLI and configuration

- Command-line options losing to `[[operations]]` and `[phases]` settings in the configuration file.
- Runs ending in authentication errors when the `--auth-wfc` login endpoint starts after the API.
- Internal error or ignored Ctrl-C when interrupting `st run` and `st fuzz`.
- `st explain ST112` suggesting `--exclude-checks max_response_time`, which `st run` rejects.
- Baseline of the matching `[[project]]` ignored by the run summary, `--baseline-update` and `--baseline-prune`.
- Login-based auth dropping still-valid credentials when a re-login fails, and hiding the login error.
- Shrink `st run` failures to a minimal example, so `--no-shrink` takes effect.
- Stop `schemathesis.toml` discovery at the root of a git worktree or submodule.
- `UnicodeEncodeError` in CLI output on non-UTF-8 streams, such as piped output on Windows.

#### pytest and Python API

- Shrink failing inputs to a minimal example in pytest, Hypothesis and stateful tests.
- Show argument values in failing examples of other Hypothesis tests run alongside Schemathesis.
- `AttributeError` in `validate_response()` for unsupported response types.
- ASGI applications receiving requests before lifespan startup completes when tested with several workers.
- Replay expired-token requests with fresh credentials from per-test and `as_strategy()` auth providers.
- Honor `retry_on` of per-test and `as_strategy()` auth providers, retrying `401` responses by default.

## [4.33.4](https://github.com/schemathesis/schemathesis/compare/v4.33.3...v4.33.4) - 2026-11-12

### :bug: Fixed

- Multipart file parts without a filename for optional uploads declared as `anyOf` with `null`.
- Runtime error on successful YAML responses that fail to parse, e.g. containing control characters.
- Missing `application/json` content type on multipart parts for optional objects declared as `anyOf` with `null`.

## [4.33.3](https://github.com/schemathesis/schemathesis/compare/v4.33.2...v4.33.3) - 2026-11-12

### :racing_car: Performance

- Faster pytest plugin loading and Hypothesis setup on large schemas.

### :bug: Fixed

#### Inferred links

- Links using Swagger 2.0 HTML or other non-identifier response bodies as the created resource id.
- Links treating `anyOf`/`oneOf` array-or-null fields named like `customer_id` as a single identifier.
- Missing links for request bodies declared as `anyOf`/`oneOf` of an array and `null`.
- Links filling `format: uuid` parameters from integer foreign keys or bare created ids.
- Links filling body fields and parameters with mistyped values or ids from same-named collections elsewhere.
- Links learned from `Location` headers or body URLs leaking via shared responses in other files.
- Links never learned from `Location` headers pointing to paths without a `GET` operation.
- Links from response body URLs never learned once an operation returned 20 empty pages.

#### Stateful testing and fuzzing

- Stateful links combining values from different list items, e.g. one item's `owner` with another's `id`.
- Links from `2XX` or `default` responses followed on status codes another response declares.
- Link calibration lowering correct links' reuse on 4xx responses unrelated to the linked values.
- Internal error when a link targets an operation with an unresolvable `$ref`.
- Links with `body.<name>` parameters sending only the linked fields as the request body.
- Stateful `--max-time` runs never learning links from their own `Location` headers or body URLs.
- Stateful phase ending with an unlabeled error when one operation's schema cannot generate data.

#### Data generation

- Custom `encoding` ignored for form fields declared in `allOf` branches.
- Coverage phase sending no valid body when `oneOf` branches overlap, e.g. `integer` and `number`.
- Dictionary bindings on `[*]` paths repeating entries in `uniqueItems` arrays. [#6027](https://github.com/schemathesis/schemathesis/issues/6027)
- Dictionary bindings on body paths ignoring constraints outside the bound field, e.g. `contains` or `enum`.
- Registered media type strategies sending array file properties as one part without filename. [#6057](https://github.com/schemathesis/schemathesis/issues/6057)

#### Checks and response validation

- False positive `negative_data_rejection` for `deepObject` members sent more than once.
- False positive `negative_data_rejection` for scalar values sent to form body array fields.
- False positive `allow_header_conformance` when a templated path matching the URL declares the method.
- False positive and internal error in `negative_data_rejection` for `deepObject` members under `$ref`. [#6025](https://github.com/schemathesis/schemathesis/issues/6025) [#6028](https://github.com/schemathesis/schemathesis/issues/6028)
- False positive `positive_data_acceptance` when a `body.*` override sets a field sharing its `$ref` with others. [#6026](https://github.com/schemathesis/schemathesis/issues/6026)
- False negatives and positives in `negative_data_rejection` for non-body parameters behind `$ref` or `allOf`.
- False positive `positive_data_acceptance` when error feedback adds undeclared properties to closed objects. [#6056](https://github.com/schemathesis/schemathesis/issues/6056)
- Internal names like `schema000001` in `negative_data_rejection` and response conformance failure messages.

#### CLI and configuration

- Configured `Authorization` headers replaced by netrc credentials for the same host.
- Cache replay sending requests without auth providers or `[auth.openapi]` credentials.
- Same schema error repeated for one operation in CLI output, JUnit and HTML reports.

#### pytest and Python API

- `[parameters]` and `[[operations]]` headers ignored by `as_strategy()`, `as_state_machine()` and linked `st fuzz` steps.
- `ignored_auth` sending two extra requests per authenticated success in pytest and `call_and_validate()`.
- Blank argument values in Hypothesis failures of pytest sessions without Schemathesis tests.
- Missing pytest warnings for unresolvable references, unsupported regex patterns and other schema problems.
- `FileNotFoundError` in pytest VCR, HAR and JUnit reports when their directory does not exist.
- Slow `pytest-xdist` runs with growing memory when any report is enabled.

## [4.33.2](https://github.com/schemathesis/schemathesis/compare/v4.33.1...v4.33.2) - 2026-11-11

### :bug: Fixed

#### Inferred links

- Links sending a scalar identifier into array fields like `customer_ids`.
- Missing links for fields inside nullable request body arrays, e.g. `type: [array, null]`.
- Missing links for fields inherited through `allOf` chains reusing a schema name across files.
- Links treating `PUT` updaters as creators when the collection's `POST` is a path item `$ref`.
- Links passing ids between unrelated resources whose `$ref` ends in `items` or `schema`.
- Links using HTML, PDF or `application/sdp` response bodies as the created resource id.
- Missing links for fields inside request body arrays behind components that only reference another.
- Links copying a related resource's field into a request body field whose `enum` rejects it.
- Links treating array fields named like `customer_id` as a single identifier.
- Links filling a parent's `{id}` with a nested item's id, e.g. in `/options/{id}/entry/{entrypk}`.
- No inferred links for responses whose schema lives in another file and references its siblings.
- Links filling `*_name` header parameters with an unrelated `name` field.
- Missing links and an internal error for response schemas with their own `$id` and `$defs`.
- Links passing values from collections like `/managed/devices` into unrelated operations like `/devices/{serial}`.
- Missing links for body fields and query filters named after a resource, e.g. `part`, `?company=`.
- Links filling path parameters from `writeOnly` response fields behind `$ref` or marked `x-writeOnly`.
- Missing links for responses naming the resource id `pk`, as in Django REST Framework.
- Links sending a whole list or an unrelated object as an array request body item.
- Links passing path parameters like `{id}` between unrelated resources, e.g. a customer id into `/orders/{id}`.
- Links reading values from fields no `oneOf` branch declares, e.g. `checkID` for `/checks/{checkID}`.
- Links copying a fetched value into an update body field whose `$ref` enum rejects it.
- Links reading values from map properties named after the path, e.g. `tags` in `PATCH /orders/{id}/tags`.
- Missing links for nested body fields and response fields named like `part_pk` or `customer-id`.
- Links filling `format: uuid` parameters with the resource's integer `id`.

#### Stateful testing and fuzzing

- Links learned from `Location` headers or body URLs reaching other operations sharing a `$ref` response.
- Stateful testing failing when operations share a response defined in another file.
- Resource pool forgetting live ids after a DELETE, e.g. the org after `DELETE /orgs/1/users/7`.
- Captured ids sent to the wrong resource when an operation documents several 2xx responses.
- Fuzzing not reusing ids returned next to the resource, e.g. `{bookingid, booking}`.
- `st fuzz` dropping generated request body fields next to the ones a link sets.

#### Data generation

- Schema-level `examples` reached through `$ref` chains ignored in the examples phase.
- Send `content` parameters with `+json` or `charset` JSON media types as JSON text.
- Coverage phase generating invalid or missing positive cases behind components that only reference another.
- Internal error during generation for string schemas with a pattern and a huge `maxLength`.
- Coverage phase sending request bodies of tens of megabytes for arrays with a large `maxItems`.
- Strings skipping an optional `pattern` group never generated when `minLength` is set.
- Stale constants recorded for form fields with a custom `encoding`.
- Optional multipart fields with a custom `encoding` never generated.

#### Checks and response validation

- False positive `negative_data_rejection` for form body values another `anyOf` branch accepts as text.
- False positive `negative_data_rejection` for `deepObject` members sent as valid strings. [#5902](https://github.com/schemathesis/schemathesis/issues/5902)
- False positive `negative_data_rejection` for string bodies with text media types other than `text/plain`.
- False `JSON deserialization error` for `application/jwt` responses; send `+jwt` request bodies as text.
- False `Content deserialization error` for WSGI app responses declaring a non-UTF-8 `charset`.
- Open API 3.2 media types referenced from another file leaving responses unvalidated and without links.

#### CLI and configuration

- `[[operations]]` auth and headers leaking to other operations.
- `[generation] mode` from the config file ignored by `st run` and `st fuzz`.
- `after_validate` hook never called by `st run` and `st fuzz`.
- `SCHEMATHESIS_HOOKS` ignored or loaded too late for its CLI options when the config file sets `hooks`.
- Coverage and examples phases sending requests without credentials learned by auth inference.
- `--auth-wfc` ignored and `--report wfc` writing an empty report for GraphQL schemas.
- Sporadic `BlockingIOError` runtime errors with multiple workers on free-threaded Python.

#### pytest and Python API

- False positive `positive_data_acceptance` in pytest for required bodies with unresolvable references.
- Collection error in pytest for all operations when one example `$ref` cannot be resolved.
- Class-based checks' `after_run` never called for `as_state_machine().TestCase` under pytest.
- `after_run` of class-based checks dropping failures under `pytest-xdist` and firing for deselected tests.
- `TypeError` when building `schemathesis.CheckContext` without the `response_checks` keyword.
- `ModuleNotFoundError` for the documented `from schemathesis.stateful import APIStateMachine`.

#### gRPC

- gRPC calls ignoring `request-retries` on connection errors and timeouts.
- Silently unauthenticated gRPC calls with `auth.set_from_requests`; report it as unsupported.
- gRPC error details in `grpc-status-details-bin` shown as `<EMPTY>` in failure output.
- Internal error in failure output for gRPC OK responses with invalid well-known values.

#### `st replay`

- `st replay` dropping recorded request body fields next to the ones a link sets, including top-level arrays.

## [4.33.1](https://github.com/schemathesis/schemathesis/compare/v4.33.0...v4.33.1) - 2026-11-04

### :bug: Fixed

#### gRPC

- Raw `ModuleNotFoundError` from `schemathesis.grpc.from_path` and the pytest plugin without the `grpc` extra.
- gRPC services in files another package imports skipped silently and unselectable with `--include-name`.
- `expected-statuses` rejecting gRPC status names such as `UNAVAILABLE`.
- gRPC responses, output and reports showing HTTP status codes instead of gRPC statuses.
- `response.json()` failing on gRPC responses in custom checks.
- Unclear errors from `case.as_curl_command()` and `case.as_transport_kwargs()` on gRPC cases.
- `--auth-wfc` and `--report wfc` silently misbehaving with gRPC schemas.
- connect-go request decoding failures not reported as ST119.
- gRPC Channelz, CSDS and health services tested as part of the API.
- Coverage phase for gRPC skipping later `oneof` branches, non-finite floats and length boundaries.
- gRPC values violating empty protovalidate ranges such as `gt: 5, lt: 5`.
- Coverage phase crash on gRPC messages whose required `oneof` refers to itself.
- gRPC `UNAVAILABLE` response times inflated by a server reachability check.
- gRPC connection errors hiding details for HTTP/1 servers and missing client certificates.
- gRPC TLS failures reported as connection failures on grpcio 1.72 to 1.76.
- Misleading gRPC reflection errors for rejected credentials, timeouts and servers without user services.

#### `st replay`

- `st replay` resending recorded ids for inferred links that pick an item from a list response.
- `st replay` resending recorded GraphQL ids instead of taking them again from earlier responses.
- `st replay` resending recorded gRPC values instead of taking them again from earlier responses.
- `st replay` sending masked gRPC metadata instead of credentials from `-H` or config.

#### Stateful testing

- Missing inferred stateful links for resources whose schemas reference `$defs` under a nested `$id`.
- Explicit links in path items from external files not selected and duplicated by inference.
- Stateful reproductions omitting earlier writes to the same resource, such as a preceding `DELETE`.
- `st fuzz` and stateful testing counting requests unanswered after an API outage as errored.

#### Schema loading

- Schema error for security schemes defined through a chain of `$ref`s.
- Missing parameters when a cross-file `$ref` chain repeats the same pointer in different files.
- No API operations found when a path item `$ref` points to another `$ref`.
- Traceback when loading descriptor sets with other extensions, or non-UTF-8 schema files.

#### Data generation

- Crash in the examples phase on `$ref` Example Objects inside a schema's `examples` map.
- Fuzzing failing the `filter_too_much` health check when ids reused from responses contain `/`.
- `RecursionError` during generation for self-referencing arrays with `prefixItems` or `contains`.
- False positive `positive_data_acceptance` for `dependentRequired` objects behind `$ref` in coverage. [#5898](https://github.com/schemathesis/schemathesis/issues/5898)

#### Others

- Traceback when `--tls-verify` points to a missing CA bundle.
- Unserved operations counted as tested and passed.
- Crash writing the HAR report for `Cookie` headers the cookie parser rejects.

## [4.33.0](https://github.com/schemathesis/schemathesis/compare/v4.32.7...v4.33.0) - 2026-11-01

### :rocket: Added

- Coverage phase for GraphQL schemas.
- `response_schema_conformance` checks GraphQL `data` for missing, unrequested and mistyped fields.
- Fuzzing unary gRPC methods through server reflection or descriptor sets.
- XML request bodies follow Open API 3.2 `nodeType` (`attribute`, `element`, `text`, `cdata`).
- Cookie parameters follow Open API 3.2 `style: cookie`.
- `response_schema_conformance` checks JSON Lines and JSON Text Sequence responses against Open API 3.2 `itemSchema`.

### :racing_car: Performance

- Faster pytest collection with lower memory: coverage phase cases are built when a test runs.

### :wrench: Changed

- WFC reports declare report schema version `0.10.0`, from WFC 0.13.0.

### :bug: Fixed

#### Coverage phase

- Descriptions naming optional parameters the request does not send.
- Request body schemas modified when they declare `examples`.
- `null` values described as "Value null value".
- Locations for tuple array negatives missing the item index.
- Valid optional `null` query parameters sent as `null` in cases targeting a sibling.
- Values generated from `not` schemas described by the inner schema's scenario.
- Cases dropped when they differ only in their binary payload.
- Strings outside the configured `generation.codec`.
- Header and cookie values containing characters from `exclude-header-characters`.

#### Data generation

- Crash when generating unique arrays of binary strings.
- Generated strings failing `pattern` when combined with `minLength` / `maxLength`.
- Generated arrays failing `maxContains`, or `not: {uniqueItems: true}` alongside `prefixItems` / `contains`.
- Valid strings never generated for `pattern` with optional or repeated parts combined with length bounds.
- Open API 2.0 parameter `x-example` drawn twice as often in fuzzing.
- Example Objects in list-style `examples` used as the example itself.
- Negative cookie values outside RFC 6265 cookie-octets, causing false `negative_data_rejection` failures.
- Open API 3.2 Example Objects with `dataValue` or `serializedValue` sent as the example itself.
- Example Objects referenced via `$ref` ignored in bodies and responses, or crashing in external files.
- Example Objects reached through `$ref` chains ignored, or sent as the `$ref` object itself.

#### Request serialization

- Objects and arrays inside header and query parameter values sent as Python repr.
- `xml` settings ignored for schemas reached through `$ref` chains or declared beside a `$ref`.
- Reject unbound XML prefixes outside the element whose attribute declares their namespace.
- Serialize XML elements using a namespace prefix that a later sibling attribute declares.
- Malformed XML when a primitive or array schema's `xml.name` is not a valid XML name.

#### GraphQL

- Invalid `@oneOf` input objects in positive GraphQL tests.
- Schema hooks applied twice to GraphQL stateful cases.
- GraphQL stateful phase crashing with `--generation-unique-inputs`.
- All GraphQL fields sharing the `[POST ]` test id with `schemathesis.pytest.from_fixture`.

#### Schema loading

- Generic "Schema Error" message hiding why an operation failed to load.
- References to a relative `$id` reported as unresolvable.
- Unvalidated responses and false reference errors for a `$ref` relative to the enclosing `$id`.
- Unvalidated responses and false reference errors for `./` or `../` references to a relative `$id`.
- Internal error on a non-string `$ref` in path items, parameters, request bodies or responses.
- Internal error on a numeric `openapi` version, such as an unquoted `3.1` in YAML.
- Internal error on a Swagger 2.0 or Open API 3.0 schema without `paths`.
- Internal error or wrong schema shown for response failures inside schemas reached through `$dynamicRef`.
- False schema error for references inside nested schemas that declare their own `$id`.
- Response and request body schemas ignored when a nested `$id` schema references its own `$defs`.
- False schema error for Open API 3.1 response schemas with `prefixItems` or array-form `items`.
- Open API 3.2 media type objects behind `$ref` ignored in data generation and response validation.
- Internal error on a response `content` or media type that is not an object.
- Internal error on a base URL or origin with a non-numeric or out-of-range port.

#### Checks

- False positive `ignored_auth` when an auth header's name case differs from the security scheme.
- Response headers declared with `content` instead of `schema` never validated by `response_headers_conformance`.
- False positive `response_schema_conformance` for Open API 3.2 discriminators with `defaultMapping`.
- False positive `response_schema_conformance` for discriminator values pinned by the branch's `enum` or `const`.

#### Authentication

- Token fetch cooldown failure reported twice in stateful testing.
- Expired auth tokens never refreshed in stateful testing, `st fuzz` and pytest state machines.
- Configured `proxy` skipped by dynamic auth token requests, WFC login and loading schemas from URLs.
- Dynamic auth token requests and WFC login waiting without limit when no request timeout is set.

#### Timeouts and outages

- Runs with `--max-time` continuing after a request times out at the time limit.
- `st fuzz` hiding errors raised as the time limit is reached.
- False `Network Error` when `--max-time` runs out while a response body is still arriving.
- False `Connection failed` and unsupported API capabilities when a response body outlasts `--request-timeout`.
- False `Connection failed` when a schema response body outlasts the timeout.
- Outage reports leading with hanging requests, repeating cut-off ones as network errors, with misleading tips.
- Outage reports omitting the request that crashed the server when it timed out.
- `st fuzz` hiding the error of the request that crashed the server.

#### Test execution

- `st fuzz` crashing with `dictionary changed size during iteration` when auth is enforced.
- `st fuzz` ignoring `--generation-unique-inputs`.
- Operations reported as skipped, with no error shown, when an unexpected error crashes them.
- Stateful phase reported as skipped, with exit code 0, when an unexpected error crashes it.
- Stateful tests replaying scenarios saved in the example database for a different API.
- Runs with `--generation-unique-inputs` spinning without requests until `--max-time` once inputs run out.
- Occasional exit code 0 and skipped stateful phase after an `object_level_authorization` failure.

#### Reporting

- `st replay` not finding a case ID after a later run records the same failure.
- Failure and error headers missing separators for operation names as wide as the terminal.
- Repeated traceback frames for errors replayed under `--generation-unique-inputs`.
- Internal error and empty report files when enabling Allure reports without the `allure` extra.
- Test case summary counting errored and skipped cases as passed.
- Probe requests from checks counted as generated and skipped test cases.
- Per-operation `warnings` settings ignored for `rate_limited`, `missing_test_data` and other response warnings.

## [4.32.7](https://github.com/schemathesis/schemathesis/compare/v4.32.6...v4.32.7) - 2026-10-28

### :bug: Fixed

- Compatibility with pytest 9.2.

## [4.32.6](https://github.com/schemathesis/schemathesis/compare/v4.32.5...v4.32.6) - 2026-10-27

### :racing_car: Performance

- Lower memory use for patterns like `^.{0,102400}$`.
- Faster positive coverage phase on large nested request bodies.
- Faster coverage phase startup in negative mode for path parameters declared with `content`.
- Lower coverage phase memory on large `$ref`-heavy schemas.

### :wrench: Changed

- Coverage phase covers boundary lengths of password-style patterns like `^(?=.*\d)[a-z\d]*$`.
- Coverage phase sends 65,537-character strings to request body fields without `maxLength`.
- Coverage phase sends `2**63` to numeric fields without an upper bound.
- Coverage phase sends blank values for numeric path and query parameters.

### :bug: Fixed

#### Inferred stateful links

- Links passing resource ids into name parameters like `{username}`.
- Links filling `*_name` query filters with an unrelated `name` field.
- Links filling name parameters with a bare value an unrelated `POST` returns.
- Links filling `*_name` query filters with a field naming another resource.
- Missing links for camelCase query parameters like `projectName`. [#5641](https://github.com/schemathesis/schemathesis/issues/5641)

#### GraphQL stateful testing

- Mutation result types like `DeleteNote` or `UpdateNote` treated as separate resources.
- Mutations skipped when they wrap results in payload types, such as `CreateNotePayload`.
- Random ids sent to delete mutations returning `Boolean` or payloads.
- Multi-word deletes like `deleteBookCover` linked to the wrong resource.

#### Data generation

- Valid examples dropped when several `discriminator.mapping` values point to the same schema. [#5631](https://github.com/schemathesis/schemathesis/issues/5631)
- Schema examples, multipart filenames and query serialization lost for `$ref` alias components or `$ref` siblings.
- Patterns dropped for a hyphen beside a class escape, such as `[\w-/]`.
- Captured values dropped from request bodies missing required fields in the examples phase with `fill-missing`.

#### Authentication

- WFC and dynamic cookie auth over WSGI failing for cookie names like `user[id]` or `a@b`.
- Python traceback printed for WFC login failures, such as a dropped connection.

#### `--max-time`

- Overrun by a request that is still waiting for a response.
- Operations unreached under `--max-time` missing the `Time limit reached` skip reason.

#### Others

- Operations left untested when a malformed request body media type sits beside a valid one.
- False positive `positive_data_acceptance` in coverage for multipart bodies with custom `encoding.contentType` strategies.
- Serialization error for XML multipart parts with arrays of `$ref` items.
- Object-level authorization failures replaying only the peer's request in `--report pytest` and cURL output.

## [4.32.5](https://github.com/schemathesis/schemathesis/compare/v4.32.4...v4.32.5) - 2026-10-26

### :rocket: Added

- `Case.auth_identity`: name of the WFC auth entry a case was sent with.
- Built-in PNG, JPEG, GIF and WebP request bodies for `image/*` media types.

### :wrench: Changed

- Docker images use Python 3.14.9.

### :bug: Fixed

- Stateful authentication failures hidden or reported as a Hypothesis traceback.
- pytest HTML report counting tested operations as errored when some of their tests errored.
- Missing filename on `multipart/form-data` binary parts declared via `$ref`.
- Missing multipart filenames and part encodings for a `$ref` body schema with nested references.
- Coverage phase filling required binary multipart parts declared via `$ref` with `str` values.
- Type hints rejecting `tag` and `operation_id` filters in auth `apply_to`/`skip_for`.
- Stateful phase blaming filters when linked operations have unparsable required request bodies.
- Internal `x-bundled` location in errors for invalid response schemas behind `$ref`.
- Health check failure in negative mode for operations with only an unconstrained binary body.
- False negative `negative_data_rejection` for invalid path parameters on Open API 2.0.
- Captured values and schema `example` unused for `$ref` request bodies with nested references.
- `st fuzz` showing "No issues found" when `warnings.fail-on` fails the run.
- `st run` requests hanging indefinitely when `--request-timeout` is not set.
- Python spelling like `True` or `None` sent in binary bodies and multipart file parts.
- Missing dynamic auth config suggestion for login bodies behind `$ref` with nested references.
- Multipart parts serialized with another multipart media type's schema and `encoding`.
- Serialization error for negative cases of `multipart/form-data` file arrays with `encoding.contentType`.
- Internal error in `st fuzz` for unknown checks in the configuration file.
- Coverage phase sending or dropping list-style request body `examples` of Example Objects.

## [4.32.4](https://github.com/schemathesis/schemathesis/compare/v4.32.3...v4.32.4) - 2026-10-22

### :bug: Fixed

- `st fuzz --mode=negative` running no scenarios when startup exceeds `--max-time`.
- Crash on WSGI apps for `multipart/form-data` bodies that are arrays or scalars.
- Missing form encoding for `application/x-www-form-urlencoded` bodies declared with media-type parameters.
- False positive `negative_data_rejection` for request bodies declared with media-type parameters.
- Missing extra-properties hint in `positive_data_acceptance` for bodies declared with media-type parameters.
- Wrong XML root element when a media range like `*/*` is declared before `application/xml`.
- `Case.call` dropping a `json=` or `data=` body on WSGI apps or over `null`/binary bodies.
- Stateful phase skipped and wrong API link counts for chained `$ref` responses or links.
- Header values, tokens included, leaking into the WFC missing-header error on WSGI apps.
- Coverage phase sending a captured child id under the wrong parent on nested routes.
- Coverage phase sending "Missing `Authorization`" cases with the configured credentials under `--generation-unique-inputs` or when a hook reads `case.meta`.
- Coverage phase counting Content-Type negative cases as rejected valid data when a hook edits headers.
- Report undeclared-method coverage probes as negative for `application/x-www-form-urlencoded` bodies.
- Coverage phase counting `Content-Type` negative cases as rejected valid data when a hook edits headers.

## [4.32.3](https://github.com/schemathesis/schemathesis/compare/v4.32.2...v4.32.3) - 2026-10-21

### :bug: Fixed

- Crash on WSGI apps for `application/x-www-form-urlencoded` bodies that are arrays or scalars.
- GraphQL ignoring `operation-ordering = "none"`.
- Missing VCR/HAR entries for stateful and `st fuzz` network errors, and `st fuzz` curl reproductions.
- Crash on non-object entries in response `examples`.
- Auth from `set_from_requests` not applied to WSGI apps.
- `pytest` failing with `Unknown config option: timeout` for tests under `/app` in Docker images.
- Missing help footer in `st fuzz` error output.
- Coverage and fuzzing phases ignoring `$ref`'d parameter examples.

## [4.32.2](https://github.com/schemathesis/schemathesis/compare/v4.32.1...v4.32.2) - 2026-10-20

### :racing_car: Performance

- ~10% faster coverage phase on deeply nested request bodies.
- ~5% faster stateful phase when operations reuse values captured from earlier responses.

### :bug: Fixed

#### `st fuzz`

- Send a single listed identifier when `st fuzz` follows links from list responses.
- `st fuzz --mode=negative` crash on operations with nothing to negate.
- List written reports when `st fuzz` stops on a fatal error like an unreachable schema.
- Keep `st fuzz` running past `Inconsistent data generation` errors caused by changing server state.

#### Stateful testing

- Use captured values for body fields under digit-named properties.
- Link inference from response URLs running when `location-headers` is not in `inference.algorithms`.
- Crash and wrong link bodies for request body properties named with non-ASCII digits like `²`.

#### Coverage phase

- Invalid positive bodies in the coverage phase for `allOf` branches with `patternProperties` beside `additionalProperties`.
- Duplicate coverage-phase `default` case equal to `example` when `examples` is also declared.
- Duplicate requests in the coverage phase for operations with a request body.

#### Data generation

- `RecursionError` during generation for arrays whose `items` or `contains` refer back to an enclosing schema.
- `Failed Health Check` for request bodies with several `$`-anchored `pattern` strings. [#5491](https://github.com/schemathesis/schemathesis/issues/5491)
- `Failed Health Check` for strings whose `pattern` is stricter than their `format`. [#5491](https://github.com/schemathesis/schemathesis/issues/5491)
- Match custom payload strategies to concrete media types selected from wildcard request declarations.

#### Request serialization

- Serialize XML array items that declare their own `prefix` and `namespace`.
- Malformed XML or wrong tags for prefixed nested properties and array items shared via `$ref`.
- Missing boundary in `multipart/mixed` request `Content-Type` headers.

#### Checks

- False positive `negative_data_rejection` for path and query parameters whose sent text is valid.
- False positive `negative_data_rejection` when configured auth refilled a negated auth header.
- False results in `response_headers_conformance` for OpenAPI 3.1 type lists and `1_0`-style numbers.
- False positive `response_headers_conformance` for object-typed response headers.
- False positive `ignored_auth` when the invalid-auth probe dropped the case's other headers.
- `ValueError` crash in `use_after_free` and `ensure_resource_availability` for non-ASCII digit `Age` headers.

#### `--rate-limit=auto`

- Show the 429 response for failures on waited-out rate limits with `--rate-limit=auto`.
- Unchecked retried `429` responses outside stateful testing with `--rate-limit=auto`.

#### Reports

- `LookupError` crash in VCR reports and garbled HAR bodies for non-UTF-8 response charsets.
- Missing `Identity:` line in JUnit and Allure failure reports.
- Sign-up and login requests counted as tests in WFC, JUnit, Allure and HTML reports.

#### GraphQL

- `FrozenInstanceError` crash in GraphQL testing with `graphql-core` 3.3.
- `AttributeError` crash with `exclude(deprecated=True)` on GraphQL schemas; skip `@deprecated` fields.

#### Others

- Configured `User-Agent` missing from `case.headers` in `before_call` hooks in coverage and examples phases.

## [4.32.1](https://github.com/schemathesis/schemathesis/compare/v4.32.0...v4.32.1) - 2026-10-19

### :racing_car: Performance

- ~5% faster stateful testing.
- ~20% faster stateful testing on APIs with many links.
- ~20% faster positive coverage phase on deeply nested request bodies.
- Up to ~100x less time spent on "Response violates schema" failure messages.

### :bug: Fixed

- `RecursionError` in negative testing of self-referencing `additionalProperties` schemas.

## [4.32.0](https://github.com/schemathesis/schemathesis/compare/v4.31.1...v4.32.0) - 2026-10-18

### :rocket: Added

- Captured resource ids fill fields of array items and `$ref` objects in request bodies. [#5417](https://github.com/schemathesis/schemathesis/issues/5417)
- Captured resource ids fill fields of top-level array request body items.
- Captured resource ids fill request body fields declared through nested `allOf`/`oneOf`/`anyOf`.
- Stateful links inferred from same-origin URLs in response bodies (e.g. DRF hyperlinked fields).
- Stateful links inferred into fields of top-level array request body items.
- `#regex:` extractor for `$response.body#/pointer` link expressions.
- Error feedback constrains request body fields declared in every `allOf`/`oneOf`/`anyOf` branch.
- Stable failure codes (`ST101`, ...) in run output and HTML, NDJSON, JSON and JUnit reports.
- `st explain <code>` describes a failure, how to fix it and how to turn it off.
- `--report pytest` writes failures as standalone pytest tests. [#2999](https://github.com/schemathesis/schemathesis/issues/2999)
- HTML report filters by path, failure kind and method.
- HTML report permalinks to operations and failing cases that copy the URL on click.

### :wrench: Changed

- `before_init_operation` hooks run once per operation, not on every lookup.
- Clearer failure titles, such as `Deleted resource still available` instead of `Use after free`.
- Stateful scenarios stop repeating a starting operation whose responses give later steps no data.
- Capability probes wait as long as test requests (10s) when `--request-timeout` is unset.
- GraphQL failures report under their matching check, such as `negative_data_rejection`, not `not_a_server_error`.
- HTML report lists failures and failed operations most severe first.
- HTML report shows run details above warnings and the first 10 operations of each warning.
- HTML report gives operation paths more room than failure names.
- HTML report wraps long reproduction commands.

### :racing_car: Performance

- Examples phase up to ~130x faster on schemas with shared references and no examples.
- Faster coverage phase for large enums, wide objects, nested bodies and many headers.
- ~20% faster CLI startup.
- Coverage phase up to ~5x faster on UUID and date fields that also declare a matching `pattern`.
- Coverage phase up to ~40% faster on schemas with patterns the regex engine rejects.
- Coverage phase up to ~18% faster on operations with many negative cases.
- Coverage phase up to ~18x faster on length-bounded strings whose `pattern` has anchors or lookarounds.
- Faster dependency inference on large schemas and shared or recursive references.
- Unreachable remote references time out once per run.
- Response validation up to ~8x faster with ~6x less memory on APIs reusing response schemas.
- HTML report up to ~20% smaller on runs with many failures.
- Up to ~2x less memory and ~40% faster generation on APIs repeating recursive request bodies.
- Stateful phase avoids re-running flaky suites that find no new failures.

### :bug: Fixed

#### Inferred stateful links

- Runtime-inferred links lost for response statuses the schema does not document.
- Missing links for path parameters named after a resource and its field (e.g. `{order_seq}`).
- Missing links for Django-style `_pk` parameters and body fields (e.g. `{order_pk}`).
- Missing links from a collection's listing to operations nested under its items.
- Missing links for parent path parameters the item carries (e.g. `Shipment.warehouseId`).
- Values read from `204` and `205` responses, which have no body.
- Links reading fields that values of map-shaped responses do not declare.
- Links echoing a read value the update's `enum` rejects (e.g. a `deleted` status).
- Links reading or filling `readOnly` request body fields (e.g. behind `$ref` or `allOf`).
- `Location` links overwriting each other when several targets share a status code.
- `Location` links extracting wrong path parameters with base paths, queries or regex characters.
- Link and undeclared path parameter order varying between runs.

#### Stateful testing

- Scenarios mostly starting from the alphabetically first operation.
- Scenarios ending early on request bodies with optional `readOnly` fields.
- Keep generated fields of nested objects and array items when merging link `requestBody` values. [#5416](https://github.com/schemathesis/schemathesis/issues/5416)
- GraphQL steps ignoring captured resource ids in about half of requests.
- Crash on path parameter names with characters such as `-`.

#### Coverage phase

- Missing large arrays of strings with `minLength` and a `\p{L}` or `(?!...)` `pattern`.
- Negative cases sending valid path or header strings for string parameters with `uniqueItems`.
- Generate positive cases for large unique arrays of UUIDs.
- Already generated cases dropped under `--max-time` once generation used up the operation's time.
- Comma-separated multipart `encoding.contentType` sent verbatim as the part Content-Type. [#5380](https://github.com/schemathesis/schemathesis/issues/5380)
- Skip reason "No examples in schema" shown for operations this phase skipped.
- Slow generation for email patterns combined with length bounds.
- Crash on `pattern` quantifiers too large to generate (e.g. `[a-z]{100000}`).

#### Data generation

- Crash on request or response schemas whose `allOf` references itself.
- Positive request bodies violating the schema after captured resource ids are filled in.
- Pick the same captured resource ids for nested-resource paths in otherwise identical runs.
- Keep example fields next to captured ids in request bodies in the examples phase.
- "Cannot generate test data" for path parameters whose `enum` values contain `/`.
- Fuzzing repeating one request under `--max-time` when auth overwrites a declared header.
- Nested objects in inline query parameter schemas serialized as their property names only.
- Form bodies dropping `additionalProperties` and object keywords for properties with `encoding.contentType`.
- Crash on `application/x-www-form-urlencoded` examples whose schema sets `exclusiveMinimum` or `exclusiveMaximum` without a bound.
- Format values generated under another operation's `codec`, `allow-x00` or `exclude-header-characters` settings.
- Crash or lone surrogates in generated strings when `generation.codec` is `None`.
- `RecursionError` on objects whose `additionalProperties` references the object itself.
- `readOnly` request body fields sent when declared via `$ref`, `allOf` or an untyped parent.

#### Checks

- Required `writeOnly` fields behind `$ref` or `allOf` reported missing from responses; present ones accepted.
- Unchecked `uuid` and `duration` formats in OpenAPI 2.0 and 3.0 response schemas.
- Unchecked discriminator values in referenced, array item, and nested property response schemas.
- "Response violates schema" messages embedding the whole response value on one line.
- Internal error instead of a failure for non-object GraphQL responses in negative mode.
- False positive `positive_data_acceptance` for header values ending with whitespace.
- Missed `ensure_resource_availability` failures after a `POST` that created the resource at its own URL.
- `object_level_authorization` sending a single-object `GET` as another user, which may create data.
- Unsorted expected statuses in `missing_required_header` failure messages.

#### `negative_data_rejection`

- False positive for valid boolean query parameters alongside `text/plain` bodies.
- False positive when `call_and_validate` receives its own body via `json=`. [#5344](https://github.com/schemathesis/schemathesis/issues/5344)
- Missed failures in the coverage phase for scalar parameters next to array or object parameters.

#### Capability probes

- API capabilities reported as unsupported, and generation narrowed, when a probe request times out.
- Generation narrowed for the whole run when probes could not connect to the API.

#### Output and warnings

- Report operations answered mostly with `409` as conflicts, not as a schema validation mismatch. [#5429](https://github.com/schemathesis/schemathesis/issues/5429)
- Dictionary mismatch warning raised when only a few operations reject the dictionary entries.
- Unmasked URL credentials in recorded commands for unknown options passed as `--option=URL`.
- Unmasked URL credentials in the terminal's schema location and `Base URL` lines.
- Double-encoded sensitive query keys in reproduction commands for raw query strings.
- `Missing test data` warning kept for operations that a later phase reached successfully.
- `Missing test data` warning for operations answering with a documented redirect.

#### Reports

- Keep URL query strings unchanged in reports and VCR cassettes, apart from masked sensitive values.
- Valueless sensitive query keys gaining a masked value in reports and cassettes.
- Invalid VCR cassettes when the command or a request URL contains a single quote.
- Empty `cookies` lists for requests and responses in HAR reports.
- Empty response `mimeType` and `redirectURL` in HAR reports.
- Long failure messages in the HTML report not limited in height, unlike response bodies.
- Clicks in the HTML report opening an unrelated row in Safari.

#### pytest, Python API and hooks

- Respect `--max-examples` and other explicit options when a hook loads a Hypothesis profile.
- Generation settings ignored by `APIOperation.as_strategy` after the same operation generated under other settings.
- `openapi.from_url` and `graphql.from_url` ignoring TLS, auth and header settings from the config.
- Crash in `schema.find_operation_by_path` on paths with doubled or missing trailing slashes.

#### Others

- `st fuzz` occasionally dropping results and reporting "Empty test suite" on slow machines.
- `st replay` reporting "operation not found in schema" for every GraphQL failure.
- Redirects followed for operations documenting a `3xx` status, reporting the target's status instead.
- Crash or wrong URL for server variable names containing dots or brackets.
- Crash on path keys containing lone surrogates.
- Crash on `Location` headers differing from a schema path by a trailing or doubled slash.

## [4.31.1](https://github.com/schemathesis/schemathesis/compare/v4.31.0...v4.31.1) - 2026-10-15

### :wrench: Changed

- `allow_header_conformance` failures show the received `Allow` header value.

### :bug: Fixed

#### `st fuzz`

- Phase line counting failed and errored scenarios as passed.
- Wrong plurals in progress, such as `1 scenarios` and `1 errors`.
- Missing "Reports:" section, including reports added via `ctx.add_report()`.

#### Output and summary

- Request timeouts not reported for operations that also fail a check.
- Fuzzing request timeouts outlasting the `--max-time` budget counted as errored but not reported.
- `errored` count in the summary including stateful steps never sent, e.g. after `--max-time`.
- Stateful request timeouts counted as errored without an entry under "ERRORS".
- Unresponsive operations in the stateful phase shown as skipped, not errored, in the summary.
- Wrong plural in `found 1 unique failures` in the summary.
- Missing "Reports:" section when `st run` stops before testing, such as on schema loading errors.
- Missing blank line between the Discord help link and the next output section.
- Missing blank line between the response body and the `Identity` line in failure output.
- Dictionary mismatch warning title differing between the warnings block and the summary.
- Timeout units warning showing large values in exponent notation, like `--request-timeout=1e+09`.
- Connection-refused tip suggesting `--url` when it is already set, without naming the address.
- Auth sign-up line showing `[auth] auto-signup = false`, which is not valid TOML on one line.
- Missing environment variable error naming the whole config value instead of the variable.
- Report directory errors omitting the `--report-dir` option and the full path that failed.

#### HTML report

- Copyable `<unknown entrypoint>` command under `python -m pytest` or `python -m schemathesis`.
- Tested operations counted as errored when some of their cases errored.
- Operations sorted as text, listing `/12` before `/4`.
- Exit note giving no reason when a startup warning fails the run.
- Horizontal scrollbar stopping short of the reproduction command's "Copy" button.
- "Top failures" showing "+1 more" instead of the fourth failure.

#### `object_level_authorization`

- Clean run reported without warning when no `peers` are configured.
- Reproduction commands not saying which user sends each request.
- `st replay` sending every step as one user, so failures replayed as fixed.

#### `negative_data_rejection` in the stateful phase

- False failures for `"5"` sent to numeric path or query parameters.
- Missed failures for invalid array and object non-body parameters.
- False failures for unknown query parameters beside `null` values of nullable parameters.

#### pytest, Python API and hooks

- Report seed under `pytest-xdist` not reproducing operations run on other workers.
- pytest runs not printing where reports were written.
- Crash when calling a `Case` built with an object or array cookie value.
- False `negative_data_rejection` failures after hooks write `"5"` to numeric parameters.

#### Others

- `--phases` not disabling the stateful phase when links are inferred for GraphQL schemas.
- `UnicodeEncodeError` for cookie values with non-Latin-1 characters.
- Slow phase startup in processes with large memory use, eating into `--max-time`.
- `UnsupportedResult` crash for property names matched by several `patternProperties`.

## [4.31.0](https://github.com/schemathesis/schemathesis/compare/v4.30.1...v4.31.0) - 2026-10-12

### :rocket: Added

- Python 3.15 support.
- Tip to check the base URL when the API refuses connections.
- `ctx.add_report()` for CLI extensions to list their reports in the terminal and HTML report.
- `auth.auto-signup` config option to disable automatic sign-up.
- Warning when most entries of a dictionary fail the schema of their parameter.
- Warning when `--request-timeout` or `max_response_time` is 1000 seconds or more.
- `object_level_authorization` check: one WFC peer reading an object another peer created.
- Error feedback stops sending unknown body fields after a Jackson `Unrecognized field` rejection.
- `--report html` and `[reports.html]` write an offline HTML report with failures and reproduction commands.

### :wrench: Changed

- Readable report names in the terminal Reports list, e.g. `JUnit` instead of `JUNIT`.
- Summary uses the same warning titles and wording as the warnings block.
- Reject `phases.coverage.generation.max-examples`; the coverage phase has no case cap.

### :bug: Fixed

#### `st fuzz`

- Skipping checks for requests sent after the first failure in a scenario.
- Not naming filters that matched no operations.
- Showing "Stop reason: Completed" when no operation was tested.
- Ignoring `warnings.fail-on` for unmatched filters.
- Summaries not accounting for operations they did not test.
- Summary missing the "Baseline" and "Filtered" counts.
- Suggesting `--wait-for-schema` on connection errors when it is already set.
- Crashing with `Inconsistent data generation` when the server stops responding.
- Success icon for an interrupted run.
- Hanging and fuzzing forever when the event consumer raises mid-run.

#### Output and exit codes

- Double blank lines and trailing spaces in output piped to a file or CI log.
- "No checks ran" given as the skip reason for operations whose requests got no response.
- Phase line showing only passes when the server stopped responding during the phase.
- Phase shown as passed when no checks ran on any of its operations.
- Phase line claiming passed scenarios when no checks ran.
- Final line reporting "No issues found" when no checks ran.
- Final line not naming why the run failed: unsaved baseline or warnings with `fail-on`.
- Exit code 1 from a `fail-on` missing-auth warning withdrawn after a later successful response.
- Exit code 1 from a `fail-on` missing-test-data warning withdrawn during stateful testing.
- API capabilities reported as unsupported when the server is unreachable.

#### Interrupting with Ctrl-C

- Baseline file written from partial results.
- Final line reporting "No issues found" or "Empty test suite".
- Phase line counting not-yet-run operations twice as skipped.

#### Missing inferred stateful links

- Paginated lists of wrapped items, e.g. `{items: [{track}]}`.
- Deeply nested body foreign keys, e.g. `shipping.address.warehouse_id`.
- Ids returned next to the created resource, e.g. `{bookingid, booking}`.
- Request body fields declared in referenced schemas, e.g. `allOf: [$ref]`.
- Paths with a version segment after the collection, e.g. `/books/v1`.
- `POST /books` to `GET /books/{title}` via request body `title`.

#### Stateful testing

- Broken inferred links for paginated lists of wrapped items.
- Inferred update links filling nested body foreign keys with the updated item's id, e.g. `recipient.clientId`.
- Inferred links sending a numeric `id` to string path parameters when a string `uuid` exists.
- Traceback and early stateful phase exit with `--mode negative` for steps with nothing to negate.
- Extraction failures listed in a different order between runs with the same seed.
- Stateful-only runs repeatedly calling operations that always return `405 Method Not Allowed`.
- Stateful phase repeating an operation's error, e.g. an unknown GraphQL scalar, as a run-level error.

#### Error feedback

- Attributing query and path parameter errors of `POST`/`PUT` requests to the body.
- Ignoring "required" errors on array item fields like `items.0.name`.
- Dropping nested-field errors like `items[0].name` or sending them as dotted body keys.
- Ignoring server errors on fields of `$ref` objects nested in the request body.
- Rounding large integer bounds, e.g. Java `long` maximum written as `2**63`.
- Unsatisfiable `allOf` request bodies after the server rejects unknown fields.

#### Data generation

- Coverage phase generating no valid values for schemas with keywords but no `type`.
- Coverage phase dropping `$ref` target constraints when sibling keywords are looser in Open API 3.1.
- Coverage phase skipping the valid array when every `example`, `examples` and `default` is invalid.
- Coverage phase skipping the object-body negative for non-object `type` when `required` precedes `properties`.
- Application constants drawn in the examples phase.
- Crash in the examples phase when a response example field holds a list of scalars.
- Crash in negative mode on schemas with a boolean `not`, e.g. `not: false`.
- Negative request bodies for `enum` or `const` schemas changing after they were generated.
- Fuzzing negative mode never generating fractional numbers for `integer` values.
- Fuzzing sending examples of query parameters the server rejected as unknown.
- Generated strings failing `pattern` when a group holds a possessive quantifier, e.g. `(a*+)`.
- Positive cases treated as negative when an auth hook adds an undeclared or differently-cased header.

#### `negative_data_rejection`

- Missed failures for integer parameters sent as `1_0`, ` 5` or non-ASCII digits.
- False positive for header values invalid only through surrounding whitespace.
- False positive for a configured `User-Agent` the schema declares as a header.

#### Configuration

- `st run` ignoring `checks` and `generation` under `[phases.<phase>]` for examples, coverage and stateful phases.
- Top-level `[[operations]]` overriding `[[project.operations]]` for the same operation.
- `[[operations]] continue-on-failure = false` not overriding a project-level `true`.
- Root-level `[servers.variables]` ignored for the schema-wide `servers` URL.
- Header `[parameters]` overrides and configured `headers` dropping each other when both are set.
- Raw `oneOf` validation text in config errors for wrong-typed `request-retries` and operation filters.

#### pytest, Python API and hooks

- pytest examples phase ignoring `[parameters]` overrides in `fill-missing` cases.
- pytest negative testing skipped as impossible on operations with configured basic auth.
- Check failures shown as a bare `Failure()` in `repr` and pytest assertion messages.
- `as_strategy(headers=...)` modifying the passed headers dictionary.
- Wildcard response deserializers like `@schemathesis.deserializer("application/*")` never matching.
- Hooks loaded from a file path in `SCHEMATHESIS_HOOKS` running several times per call.
- Coverage cases dropped when a schema `filter_case` hook depends on a global `map_case`.

#### Reports

- Duplicated and unsorted run-level check failures in JUnit and Allure reports.
- Allure reports missing coverage failures for undeclared HTTP methods.

#### Others

- `--auth-wfc` discarding `peers`, `refresh_interval` and `user` set under `[auth.wfc]`.
- `--auth-wfc-user` silently ignored when no Web Fuzzing Commons auth file is configured.
- Missing unresolvable-reference warning for responses whose `$ref` reaches it through a cycle.
- Crash on schemas with a non-object `info` or a non-string `info.title`.
- WFC auth abandoning the first user when a Swagger 2.0 `basic` case omits credentials.
- Misleading additional-properties hint when a Pydantic error names a declared field.
- `st replay` failing to load the schema for crashes recorded with `--tls-verify=false`.

### :fire: Removed

- Python 3.10 support.

## [4.30.1](https://github.com/schemathesis/schemathesis/compare/v4.30.0...v4.30.1) - 2026-10-09

### :wrench: Changed

- Report operations answered mostly with `429` as rate-limited, not as a schema validation mismatch.
- Suggest the JSON Pointer form for dotted link body expressions like `$response.body.0.id`.
- Additional-properties hint offers closing the schema or ignoring unknown fields, without blaming the schema.

### :bug: Fixed

#### False `negative_data_rejection` in the coverage phase

- Nullable and `allowEmptyValue` parameters.
- Nullable string header and cookie parameters.
- String header and cookie parameters with `items`.
- `minimum`/`maximum` on string parameters.
- Parameter enum entries like `"1"` under `type: boolean`.
- Header and cookie enums like `"true"`.
- `0` sent to boolean header and cookie parameters.

#### Others

- Empty object query values sent as a literal `{}` over WSGI.
- Random credentials for alternative security schemes sent alongside configured auth, breaking re-authentication.
- False `negative_data_rejection` for unknown query parameters beside `allowEmptyValue` string values like `0`.
- Non-ASCII bytes in generated `Bearer` tokens for valid test cases.
- Error feedback ignoring Jackson `Unrecognized field "x"` rejections from Spring APIs.
- Coverage phase crashing on header or cookie array/object examples with non-Latin-1 or newline characters.
- Negative cases negating annotation keywords like `title` or `deprecated` instead of constraints.
- Exploded object query parameters overwriting a declared query parameter of the same name.
- Crash when the cache holds an entry for a method removed from a path still in the schema.
- Pooled values paired with the wrong parent when names differ, like `id` and `project_id`.
- `st replay` marking cases as fixed when the crash file has masked values like `password`. [#5141](https://github.com/schemathesis/schemathesis/issues/5141)
- Unmasked request body fields like `password` in reproduction commands.
- `request-timeout` from the config file ignored by `st run` and `st fuzz`.
- Coverage phase sending parameter examples that `format: float` precision pushes out of range.

## [4.30.0](https://github.com/schemathesis/schemathesis/compare/v4.29.4...v4.30.0) - 2026-10-08

### :rocket: Added

- Sign up and log in automatically when the schema declares sign-up and login operations.
- Suggest a dynamic auth config when authentication fails on schemas with sign-up and login operations.
- Dependency inference links values only an item `GET` returns, like `version`, into update bodies.
- Dependency inference links ids created inside response envelopes, and `fromAirportId`-style fields to `fromAirport` objects.
- `max-stream-events` config option to stop reading Server-Sent Events streams after that many events. [#3633](https://github.com/schemathesis/schemathesis/issues/3633)

### :wrench: Changed

- Follow redirects only within the requested host; return redirects elsewhere as the response.
- `positive_data_acceptance` accepts 3xx responses by default.
- Coverage phase leads with values from earlier responses over declared parameter examples.

### :bug: Fixed

- False positive `ignored_auth` on redirects to a login page and on invalid path parameters.
- False positive `negative_data_rejection` on valid bodies after a `before_call` hook edits another part. [#5105](https://github.com/schemathesis/schemathesis/issues/5105)
- False positive `negative_data_rejection` when a `body.*` parameter override restores the mutated field.
- pytest plugin collecting `@schema.parametrize()` tests imported under names pytest would not collect.
- Schema Error on Open API 3.1 schemas using array-form `items` for tuples.
- Crash on response examples whose media type declares a boolean `schema`.
- Network error on the first redirect with `max-redirects = 0`.
- Stateful testing aborting when a few operations hang instead of skipping them.
- `st run` applying Hypothesis's CI profile over explicit options when `CI` is set. [#4391](https://github.com/schemathesis/schemathesis/issues/4391)
- Omit empty exploded-object query parameters from requests.
- Dependency inference missing links from collection listings to item path parameters like `{partition_id}`.
- Stateful testing failing with invalid inferred links when operations share a response definition.
- Schema Error "Invalid `operationRef` definition" for inferred links to templated paths.
- `ignored_auth` crash in `Case.validate_response` on schemas without an absolute base URL.
- Crash on non-string `pattern` definitions during test case generation.
- False "credentials likely invalidated" warning when an endpoint returns 401 after a successful re-login.
- Server-Sent Events: validate `schema` against the whole stream, as an array of events. [#3633](https://github.com/schemathesis/schemathesis/issues/3633)
- Spurious internal or schema error when values learned from responses alter test case generation.
- Negative mode skipping operations when `--header` sets only some required headers.
- Stateful phase failing the run on baseline failures when Hypothesis reports the suite as flaky. [#5104](https://github.com/schemathesis/schemathesis/issues/5104)
- Record pytest invocations correctly in generated reports.
- WFC report fault categories missing the `id` required by WFC Report 0.8.0.
- Engine runs against ASGI apps sending requests over the network, and crashing on WSGI apps.
- `--generation-deterministic` producing different test cases per run, and `st fuzz` ignoring `--generation-database`.
- Links with percent-encoded `operationRef` (e.g. `%7Bid%7D`) resolving to the wrong operation.
- `ResourceWarning` about unclosed streams after ASGI lifespan shutdown. [#5085](https://github.com/schemathesis/schemathesis/issues/5085)
- Reproduction commands showing the schema's base URL instead of the requested one.
- Report server outages behind port proxies like `docker run -p` once, not per operation.
- Crash in stateful testing on paths with segments like `{id}:cancel`.
- Misleading `additionalProperties` hint when the server rejects a body for its NUL characters.
- False positive `unsupported_method` for methods a templated path declares on the same URL.
- Hang or timeout error on endless Server-Sent Events streams. [#3633](https://github.com/schemathesis/schemathesis/issues/3633)
- Crash at the end of `st run` when the baseline file cannot be written.

## [4.29.4](https://github.com/schemathesis/schemathesis/compare/v4.29.3...v4.29.4) - 2026-10-06

### :bug: Fixed

#### `st run`

- Show a single `Coverage` block in `st run` output under `--max-time`.
- Report test cases that hit network errors as errored instead of skipped.
- Report test cases interrupted by crashed checks as errored.
- Missing `Network Error` details in stateful runs that also report a failure.
- Keep test runs successful when crash recording cannot write to the cache directory.
- Sanitize credentials in recorded test cases in NDJSON reports.
- Name the config section and key when a list or string is too short.
- Show the compact `[auto, 1-64]` range when `--workers` gets an out-of-range value.

#### Hooks

- Report all-rejecting `filter_case` hooks as hook errors during fuzzing.
- Report `filter_case` hooks that start rejecting mid-run during fuzzing as hook errors.
- Report `SystemExit` raised in hooks as an error instead of skipped operations or success.

#### Data generation

- Crash in the coverage phase on non-numeric `default` values of numeric schemas.
- Binary `default` of a non-string parameter sent as the default positive value in coverage.
- Report invalid schema keywords in negative mode as schema errors.
- Invalid values generated for `\S` patterns, e.g. non-breaking spaces.
- Generate ECMA-literal `&&`, `~~` and `[` inside character classes in `pattern`.

#### Request serialization

- Send multipart form booleans, nulls, and objects as `true` / `false` / `null` and JSON.
- Send non-file multipart fields as plain form fields instead of file uploads.
- Encode multipart parts with nested multipart or form-urlencoded content types.
- Use the part's own schema for the root element of XML-encoded multipart parts.
- Crash when serializing an XML body for an operation that does not declare XML.
- Send `text/plain` object and array bodies as JSON instead of Python text.

#### Schema handling

- Use the file name as the discriminator value for whole-file `$ref` branches.
- Accept response discriminator values derived from whole-file reference names.
- Resolve external `$ref` pointers in `response_schema_conformance` failure schemas.

#### `negative_data_rejection`

- False positive for form body fields that become valid strings when sent.
- False positive for `null` sent to nullable query parameters.
- False positive for `null` in query parameters alongside unsent extra parameters.
- False positive for DRF validation errors wrapped in `detail`.
- False positive for path parameters whose `anyOf` / `oneOf` accepts any string.
- Missed failure when a nullable query value is sent beside an invalid header.
- Missed failures for type mutations of nullable or `allowEmptyValue` parameters.
- Crash when cases use string query values.

#### Others

- Report GraphQL errors with multiple source locations without crashing.
- False "Network Error" on Windows when servers close reused keep-alive connections.

## [4.29.3](https://github.com/schemathesis/schemathesis/compare/v4.29.2...v4.29.3) - 2026-10-05

### :bug: Fixed

- False `negative_data_rejection` failures for nested values sent as repeated scalar query parameters.
- False `negative_data_rejection` failures for boolean spellings such as `0`, `yes`, or `True`.
- False `negative_data_rejection` failures for omitted optional query parameters beside other serialized values.

## [4.29.2](https://github.com/schemathesis/schemathesis/compare/v4.29.1...v4.29.2) - 2026-10-04

### :bug: Fixed

- Crash in the coverage phase for large arrays of binary strings.
- Missing inferred links for paths with generic identifier parameters such as `{identifier}`.
- Missing inferred links for body fields returned under differently named response schemas.
- Positive cases violating negated Unicode property patterns such as `\p{L}`.
- `FutureWarning` printed to stderr for some schema `pattern` values.
- Broken shell quoting for truncated request bodies in generated `curl` commands.
- Display report write failures with the format, path, and operating-system error.
- Missing `anyOf` negative coverage cases when a referenced schema contains invalid keywords.
- Missing invalid-format coverage cases for Open API 3.1 `$ref` with sibling keywords.
- Request bodies dropped when referenced through a plain-name `$anchor` in Open API 3.1.
- Empty schema location in failures when a `$ref` points at a whole external file.
- Negative cases never breaking query or cookie parameters given explicit values differing in name case.
- Unsupported regex patterns inside `contains` reported as Hypothesis `Unsatisfiable`.
- Config errors for invalid HTTP method values show the section and the valid values.
- Raw `ValueError` for non-JSON values such as `datetime.date` in schemas passed to `from_dict`.
- False `negative_data_rejection` failures for empty query values of parameters with `allowEmptyValue: true`.
- False `negative_data_rejection` failures for query values that become valid or disappear during serialization.
- Formatted schema errors for invalid SSE `itemSchema` definitions in response validation.
- `phases.stateful.max-steps = 50` silently capping scenarios at 6 steps.
- Report the document URL when a fragment is missing in a remote `$ref` document.
- Crash fetching a dynamic token when the client certificate file does not exist.
- Rate-limited (`429`) responses counted as rejected data in the `low_valid_rate` warning.
- Report `409` responses as conflicts, not rejected data, in the `low_valid_rate` warning. [#4932](https://github.com/schemathesis/schemathesis/issues/4932)

## [4.29.1](https://github.com/schemathesis/schemathesis/compare/v4.29.0...v4.29.1) - 2026-10-04

### :rocket: Added

- Dependency inference unwraps `result` / `data` envelopes that carry metadata such as `status` or `time`.
- Dependency inference treats `PUT /items/{name}` as the creator when nothing `POST`s to `/items`.

### :bug: Fixed

#### CLI

- Return exit code 2 for run-wide configuration errors.
- Report custom handler startup errors with a clean message.
- Stateful worker hangs after Ctrl-C from custom handlers.

#### pytest plugin

- Keep reports separate for identical schemas with different report configurations.
- Reports including results from an identical schema that did not configure reports.

#### Python API

- `ImportError` on `from schemathesis.checks import content_type_conformance` (and other built-in checks) before a schema is loaded.
- `schemathesis.check` return type: decorated functions and classes keep their own type.
- `base_url` passed to `Case.call` ignored for WSGI applications.

#### Stateful testing

- Memory growing without bound during long runs with a time limit.
- Crash in dependency inference for Open API 3.1 references to boolean schemas.
- Crash in dependency inference for Open API 3.1 boolean schemas inside `anyOf` and `oneOf`.
- Crash in dependency inference for response references targeting non-object values.
- Inferred links reading foreign keys from responses that do not declare them.

#### Data generation

- Hanging, or failing a health check, on arrays with a large `minItems`.
- Crash while processing patterns beside string length bounds too large for regex engines.
- "Failed Health Check" in negative mode for string path parameters carrying keywords of other types.
- Missing negative multipart bodies for binary fields with multiple content types.
- Preserve case-sensitive cookie parameter names.
- Dictionary bindings on body paths ignored through recursive `$ref` schemas.

#### Coverage phase

- Hanging on unique arrays with a large `minItems`.
- Crashes and invalid positive cases from YAML binary keyword values.
- Invalid positive cases for large arrays and objects beside `prefixItems`, `if`, or `unevaluatedProperties`.
- Missing positive cases for satisfiable numeric `multipleOf` schemas with large bounds.

#### Request serialization

- Send binary Open API 3.2 `querystring` parameters as percent-encoded raw queries.
- Captured array path parameters ignoring their declared Open API style.

#### Schema handling

- Report malformed Open API `servers` definitions as clean loading errors.
- Report infinite recursive and unresolvable references as clean errors.
- Report empty or non-object Open API parameter `content` as a clean error.
- Stalls of up to 30s per document carrying an unreachable `$schema` URL.

#### `negative_data_rejection`

- False positive when path and query numeric values are both valid on the wire.
- Missed failures for invalid single-element arrays in query, header or cookie parameters.
- Missed failures for invalid array or object query, header and cookie parameters.
- Missed failures when an array parameter with a valid element accompanies invalid ones.
- Missed failures for invalid path parameters beside undeclared query parameters.
- Missed failures for numeric strings violating `minimum` or other bounds.

#### Others

- False `unsupported_method` failures when a rate limiter answers an undeclared method with `429 Too Many Requests`.
- `checks.enabled = false` not disabling custom checks.
- Report undecodable JSON response bodies as JSON parsing errors.
- Missing closing delimiter in reproduce cURL commands for empty multipart bodies.

## [4.29.0](https://github.com/schemathesis/schemathesis/compare/v4.28.0...v4.29.0) - 2026-10-02

### :rocket: Added

- WFC Report output via `--report wfc` or `--report-wfc-path`.
- Dependency inference links body fields named after a collection to its items' `code`.
- `st replay` options `-H`/`--header`, `--auth`, `--auth-wfc` and `--auth-wfc-user` for replayed requests.
- Coverage Content-Type probes for malformed multipart and undeclared request media types.
- `format: binary` values include small valid PNG, JPEG, GIF, WebP, PDF and ZIP files.
- Multipart file names carry the extension of the detected file format, e.g. `image.png`.
- `use_after_free` and `ensure_resource_availability` failures note responses served from a cache.

### :wrench: Changed

- Negative test cases break a random subset of request locations instead of all of them.
- Name the pattern that stops the analysis when test data cannot be generated.
- **BREAKING**: `st run` and `st fuzz` fail with exit code 2 when nothing is tested.
- **BREAKING**: `st run` and `st fuzz` exit 2 on schema, configuration and internal errors.
- **BREAKING**: `st run`, `st fuzz` and `st replay` exit 130 when interrupted with Ctrl+C.
- Linked stateful steps send negative requests as often as scenario-starting steps.
- `st replay` step chains show each linked value as `recorded -> replayed`.
- `st replay` removes fixed crash files with masked credentials once config or CLI supplies them.
- Fuzzing and pytest seed each operation separately, so operations with identical parameters explore different inputs.
- Stateful testing targets only metrics from `generation.maximize` or explicit `hypothesis.target()` calls.
- `ignored_auth` stops probing an operation once it rejects missing and invalid credentials.
- `missing_deserializer` warning names the response media types that go unvalidated.

### :bug: Fixed

#### `st run` and `st fuzz`

- Fuzzing phase dropping data generation errors when several distinct errors occur.
- `st fuzz --help` omitting that fuzzing stops at the first failure without `--continue-on-failure`.
- `st fuzz` omitting schema errors of individual operations.
- `st fuzz` workers continuing after the first failure and reporting `Stop reason: Completed`.
- `Stop reason: Time limit reached` for runs stopped by a failure shortly before the deadline.
- `continue-on-failure` in the config file ignored.
- WFC auth skipping users in the coverage phase and settling operations on the wrong one.
- WFC auth never retrying users rejected before the API created their accounts.
- Crash when writing a baseline file into a directory that does not exist.
- Raw traceback for unreadable or malformed baseline files.
- Python spelling in config type errors, e.g. `bool: True` instead of `boolean: true`.
- Crash on TOML dates and times in the config file.

#### `st replay`

- Ignoring auth providers and `[auth.openapi]` credentials, resending masked values instead.
- Reporting a crash as fixed when its credentials were missing or rejected.
- Deleting fixed crash files that sent a masked request body value.
- Reproduce commands for stateful chains using stale recorded IDs.
- Flagging stateful steps as changed when only re-extracted IDs differ.
- Resending stale `User-Agent` and test case ID headers, or dropping `-H` headers.

#### Reports

- Schemathesis check failures marked as broken instead of failed in allure-pytest.
- Wrong Allure status for pytest errors (broken) and skips (skipped).
- Duplicate pytest Allure results for the same operation.
- pytest errors and skips marked as passed in JUnit.
- `from_fixture` tests missing from pytest Allure and JUnit results.
- Operations with schema errors missing from pytest Allure and JUnit results.
- Missing `epic` label with the API title in CLI Allure results.
- `exit_code` of `0` in `--report json` for runs aborted by a fatal error.
- `stop_reason` of `interrupted` and empty `errors` in `--report json` for runs aborted by an error.

#### Hooks

- Raw traceback and exit code 1 for errors in `before_load_schema` and `after_load_schema`.
- Keep schema example values that data generation hooks change in the examples phase.
- Apply test-scoped `filter_case` and `map_case` in the pytest coverage phase.
- Call test-scoped `after_validate`.
- Apply `apply_to` and `skip_for` filters on hooks registered by name, e.g. `hook("before_call")`.

#### Stateful testing

- Scenarios with more than 6 steps running rarely or failing with `Unsatisfiable`.
- Dependency inference ignoring `application/x-www-form-urlencoded`, `multipart/form-data` and `formData` request bodies.
- Inferred links with `*` wildcards never filling request body fields.
- Inferred links passing names as identifiers, parent names to new resources, or scalars to arrays.
- Keep operations in dependency inference when a response has an unresolvable `$ref`.
- Missing inferred links for path parameters named after a resource field, e.g. `/projects/{code}`.
- Inferred links reading response fields the schema does not define.
- Missing inferred links for fields and nested foreign keys inherited through `allOf`.
- Crash when a link fills the body of an operation accepting `*/*`.

#### Data generation

- Keywords next to a root `$ref` applied in Open API 3.0 and Swagger 2.0 schemas.
- Coverage phase sending positive custom media type bodies in negative-only mode.
- Coverage phase missing positive cases for multipart bodies with custom-encoded properties.
- Negative test data unsatisfiable for operations with plain string headers, such as FastAPI's `Header(None)`.
- Open API 3.1 `$ref` siblings dropped when the target defines the same keyword.
- Coverage phase crash on malformed `contains` keywords in Open API 3.0 schemas.
- `format: binary` strings ignoring `minLength` and `maxLength`.
- Crash instead of a schema error on malformed keywords like `minLength: "x"`.
- `--generation-unique-inputs` treating inputs that differ only in sensitive parameter values as duplicates.
- Coverage phase skipping negative cases for optional parameter combinations under `--mode negative`.
- Integer path parameters violating `enum`, `multipleOf` or `not` in positive test cases.
- Coverage phase ignoring captured identifiers for request body properties defined via `$ref`.
- False positive `negative_data_rejection` in coverage phase for parameters with unanchored `pattern` and `maxLength`.
- Coverage phase generating different values for an operation depending on how many operations were loaded before it.
- Fuzz dictionary bindings overridden by path, query or header values captured from earlier responses.

#### Request serialization

- Multipart parts for arrays of primitives labelled `application/json` while carrying raw text.
- Booleans and nulls sent as `True`/`False`/`None` in `label`, `matrix` and object-style parameters.
- Parameter styles ignored for Open API 3.1 `type` lists and implicit object or array schemas.
- Nested objects and `encoding` styles ignored in `application/x-www-form-urlencoded` bodies.
- Coverage phase stringifying nested values of JSON-encoded `content` parameters.
- Coverage phase sending a declared `Content-Type` header that names another body media type.
- Percent-encoded delimiters, missing names and dropped falsy values in `matrix`/`label`/`simple` path parameters.
- Examples and fuzzing phases sending a declared `Content-Type` header that names another media type.
- Missing multipart `boundary` when `Content-Type: multipart/form-data` is set explicitly.

#### Unsatisfiable schema messages

- Property names holding `/` or `~` printed unescaped.
- Plural `1 more branches` for a single branch.
- Name the `prefixItems` element that admits no value.
- Name conflicting keywords inside `$ref` branches of a `oneOf`.

#### False positives

- `ignored_auth` when unauthenticated requests redirect to a sign-in page.
- `ignored_auth` when an API-key cookie is passed via the `Cookie` header.
- `ignored_auth` when credentials are passed in an `Authorization` header the schema does not declare.
- `negative_data_rejection` for numeric array path parameters sent as a single number.
- `negative_data_rejection` for multipart bodies with `--generation-unique-inputs`.
- `negative_data_rejection` for string parameters declared as `anyOf`/`oneOf` with a `false` branch.
- `validation_mismatch`, `missing_test_data` and `missing_auth` warnings from undeclared-method requests.
- `validation_mismatch` and `missing_test_data` warnings from negative test cases.
- `negative_data_rejection` for repeated string query parameters whose every value is valid.
- `negative_data_rejection` for request bodies referencing a schema of a newer draft, such as one recursing through `$dynamicRef`.

#### Others

- Memory exhaustion from large `workers` values; reject values below 1.
- Crash files lost when a negative mutation stored a `bytes` value.
- Wrong or crashing request URLs for GraphQL schemas loaded from files or dictionaries.
- Crash on non-string property names from YAML 1.1 parsers, e.g. `on:`, passed to `from_dict`.
- Network errors when a server closes a keep-alive connection without `Connection: close`.
- Raw or misleading config errors for wrong value types, duplicate list items and non-string choices.
- Broken `curl` reproduction commands for request data with C1 control or Unicode line-separator characters.
- `curl` reproduction commands sending wrong bytes in fish, or `\$` for `$` in bash.
- Equal `Case` objects hashing differently when header names differ only in case.
- Oversized `curl` reproduction commands for non-ASCII request data.

### :racing_car: Performance

- Coverage phase ~1.6x faster on schemas with many `enum` or `const` positions, such as recursive request bodies.
- Coverage phase ~4x faster on recursive request bodies with `maxItems`, such as OGC CQL2 filters.

## [4.28.0](https://github.com/schemathesis/schemathesis/compare/v4.27.5...v4.28.0) - 2026-09-23

### :rocket: Added

- Fuzz dictionary bindings for GraphQL arguments via `<Type>.<field>.<argument>` keys.
- Opt-in `low_valid_rate` warning for operations that accept few of the requests sent to them.
- A server that stops accepting connections ends the run with one `Server Unavailable` error.
- `missing_test_data` warns for GraphQL operations whose responses never carry `data`.
- `st replay` retries passing crashes up to three times and reports intermittent ones as `FLAKY`.
- Dynamic auth `extract_from = "cookie"` takes a named cookie from a `Set-Cookie` login response.
- `schemathesis.errors.FailureGroup` for catching failures raised by `validate_response`.
- Support for `pytest` 8.4.
- `validate()` and `is_valid()` on request parameters for checking values against the schema.

### :bug: Fixed

- False positive `negative_data_rejection` for `regex`, `uri-reference` and similar string formats in fuzzing.
- False positive `response_schema_conformance` for HEAD responses that declare a body.
- False positive 'negative_data_rejection' for unknown query parameters next to boolean ones.
- Send examples that different parameters declare under the same name together.
- Send the value, not the name, for `examples` maps inside a parameter or body schema.
- False positive GraphQL server errors for resolver rejections labelled in error `extensions`.
- Report OpenAPI links to missing operations or unresolvable references as invalid links.
- Complete partial request body examples declared under the `examples` keyword.
- Protocol-relative `$ref` (`//host/schema.json`) failing to resolve for schemas loaded from a file.
- XML serialization error for scalar bodies under a root element with a namespace prefix.
- Generate cookie values from RFC 6265 cookie-octets only.
- Send a JSON string, not raw bytes, for top-level `format: binary` JSON bodies.

### :wrench: Changed

- Name the conflicting constraints and where they sit when test data cannot be generated.
- Report GraphQL non-nullable fields resolving to `null` as a `GraphQL schema violation`, severity high.
- `missing_test_data` names the operation that appears to supply the data an unlinked operation needs, or reports that none does.

## [4.27.5](https://github.com/schemathesis/schemathesis/compare/v4.27.4...v4.27.5) - 2026-09-20

### :bug: Fixed

- Crash on schemas where `properties` is not an object.
- Drop parameter examples built from nested ones that violate the parameter's own schema.
- Skip parameter schema `examples` values that violate that schema in the examples phase.
- Coverage phase probing methods of operations disabled via `[[operations]]`.
- Crash in the examples phase for `allOf` members with wrongly typed `examples` or `required`.
- Server-Sent Events: False positives for event payloads containing U+2028 or other control characters.
- Validate SSE events against both `itemSchema` and a sibling `schema`.
- Report a schema error instead of a generic check failure for boolean `allOf`/`anyOf` branches.

## [4.27.4](https://github.com/schemathesis/schemathesis/compare/v4.27.3...v4.27.4) - 2026-09-19

### :wrench: Changed

- Examples phase fills missing values with schema `default` values; required parameter defaults count as examples.

### :bug: Fixed

- Truncated `--report ndjson` output containing only the `Initialize` event. [#4807](https://github.com/schemathesis/schemathesis/issues/4807)
- Show an error when a report writer fails instead of truncating its output silently.
- Use `example`/`examples` declared on array items in the examples phase.
- Use property examples under `allOf`, `oneOf`, and `anyOf` at any depth in the examples phase.
- Drop self-referencing optional properties from examples instead of losing the whole body.
- Crash in the examples phase for boolean property subschemas inside recursive schemas.
- `ignored_auth` crash on generated cookie values the stdlib parser rejects. [#4804](https://github.com/schemathesis/schemathesis/issues/4804)
- Use `anyOf` branches for examples when a schema declares both `oneOf` and `anyOf`.
- Emit `example` and `x-example` values in a stable order across runs.
- Use `x-example` and `x-examples` in OpenAPI 3 parameters in the examples phase.
- Skip discriminator pins the branch's own `enum` rejects, which made those branches ungeneratable.

## [4.27.3](https://github.com/schemathesis/schemathesis/compare/v4.27.2...v4.27.3) - 2026-09-17

### :rocket: Added

- Refine generation from Luracast Restler 4xx errors.

### :racing_car: Performance

- `st` starts about 2.5x faster.

### :bug: Fixed

- Substitute only `${VAR}` in config values; `$${` escapes it, any other `$` stays literal. [#4785](https://github.com/schemathesis/schemathesis/issues/4785)
- Accept `QUERY` in `phases.coverage.unexpected-methods`. [#4787](https://github.com/schemathesis/schemathesis/issues/4787)
- Keep numeric bounds learned from 4xx errors on properties without a declared `type`.
- False positive `missing_required_header` for 404 responses on generated path parameters.
- `Schema Error` aborting operations whose 4xx responses carry a malformed `Content-Type`.
- Escape XML-illegal control characters in JUnit XML reports. [#4794](https://github.com/schemathesis/schemathesis/issues/4794)

## [4.27.2](https://github.com/schemathesis/schemathesis/compare/v4.27.1...v4.27.2) - 2026-09-15

### :bug: Fixed

- Recognize `+yaml` media types (e.g. `application/apply-patch+yaml`) and YAML content types with parameters.
- Exceed a declared `maximum`/`minimum` that lies outside the range of `format: int32`/`int64`.
- Keep percent-encoded reserved characters in the base path intact in request URLs.
- Cover path parameter `enum` and `const` values containing `/` by sending them percent-encoded.
- Name every negated location in the `negative_data_rejection` failure message.
- Send request bodies for `text/*` media types without a dedicated serializer as plain text.
- Generate `email`, `hostname` and `uri` values with a dotted domain, which strict checkers require. [#4782](https://github.com/schemathesis/schemathesis/issues/4782)
- Cover nested properties, items and enums under an `allOf` sharing a node with `additionalProperties`.
- False positive `ensure_resource_availability` when a verb other than `DELETE` removed the resource.
- False positive `negative_data_rejection` when another location's negation only adds undeclared parameters.
- False positive `ensure_resource_availability` for a `POST` to a resource URI that does not create it.
- Wrap a top-level string body in an XML element instead of sending bare text.
- Complete body `example` values that omit required fields, and skip those the schema still rejects.
- Crash when an example uses a YAML tag such as `!!binary`.
- Keep negatives that do not need the body when its media type has no serializer.
- Generate values violating `format: duration` under Swagger 2.0 and Open API 3.0.
- Generate string values where a `format` and a wider `pattern` both apply, instead of skipping the body.
- Infer links from a collection nested under a parent into its top-level resource operations.
- Cover subschemas below a `$ref` base reused across nesting levels.

## [4.27.1](https://github.com/schemathesis/schemathesis/compare/v4.27.0...v4.27.1) - 2026-09-13

### :bug: Fixed

- Decline unbuildable negated bodies instead of raising `UnsupportedSchema` during negative generation. [#4753](https://github.com/schemathesis/schemathesis/issues/4753)
- Generate a positive body and isolated negatives when a spec's `examples` mismatch its schema.
- Generate a valid object body in the coverage phase when all `example`, `examples`, and `default` values are invalid.
- Cover `items` with a valid value when a conflicting sibling `type` would otherwise silence it.
- Cover a `oneOf` branch's own properties even when it can never win exclusivity over a sibling branch.
- Send a valid multipart terminator for an empty multipart body instead of an empty request.
- Do not generate `null` as an incorrect type for nullable OpenAPI 3.0 properties.

## [4.27.0](https://github.com/schemathesis/schemathesis/compare/v4.26.1...v4.27.0) - 2026-09-12

### :rocket: Added

- Dependency inference links body fields to the collection listing their accepted values.
- Generated data reuses values from list responses, not only single-object ones.
- Generated data reuses values from responses whose schema the spec omits.
- Path parameters take values seen under the same name in earlier responses.
- Integer fields in JSON bodies draw float spellings (`2.0`) under Open API 3.1 and 3.2.
- Baseline file so CI fails only on failures that are new.
- `filter_failure` hook to drop check failures by a custom condition. [#1792](https://github.com/schemathesis/schemathesis/issues/1792)

### :wrench: Changed

- Examples phase names the parameter it cannot generate and prints its schema.
- `missing_test_data` warning tips reflect whether links reach the operation and whether stateful testing ran.
- Reports record response bodies larger than 1 MiB as a prefix with the original size.

### :racing_car: Performance

- Coverage phase ~270x faster on strings declaring `format`, `pattern`, and a length bound together. [#4593](https://github.com/schemathesis/schemathesis/issues/4593)
- Coverage phase up to 6x faster on strings carrying a `format` and a length bound.
- Strings whose length bound no `format` value can reach are ruled out without drawing.
- `format: date-time` values are built to fit a length bound instead of drawn until one fits.
- `format: email` and `format: uri` values are built to fit a length bound too.

### :bug: Fixed

#### WFC authentication

- Operations refusing every configured identity never retried without credentials.
- Operations no identity can reach left unauthenticated instead of keeping the one that got furthest.
- Every identity tried before anonymous, spending a short run on credentials that never work.
- Identity escalation stopped by a 404, leaving role-gated operations pinned to the first user.

#### Others

- No positive cases where a `format` and a length bound could not both be met. [#4592](https://github.com/schemathesis/schemathesis/issues/4592)
- `missing_auth` warning for operations that returned 2xx responses later in the run.
- Inferred links dropped for every consumer of a resource after the first with the same method.
- `KeyError` from an evicted cache entry on free-threaded Python.
- Crash with `dictionary changed size during iteration` when several workers reuse values from responses.
- Bean-validation `@Range` bounds ignored in Spring error responses.
- Spring validation errors for query parameters applied to the request body.
- Server-reported numeric bounds not applied to the items of a repeated parameter.
- Server-reported numeric bounds discarded in favour of the wider `format: int32`/`int64` range.
- `--exclude-method` and other exclusions ignored for unexpected HTTP methods in the coverage phase. [#3142](https://github.com/schemathesis/schemathesis/issues/3142)
- False positives `positive_data_acceptance` and `negative_data_rejection` for `429` responses.
- Config file and CLI values ignored when equal to an option's default.

## [4.26.1](https://github.com/schemathesis/schemathesis/compare/v4.26.0...v4.26.1) - 2026-09-09

### :rocket: Added

- `--origin` option that takes scheme, host and port, and appends the schema's own base path.

### :bug: Fixed

#### ASGI applications

- `UnicodeDecodeError` on non-ASCII response headers.
- Non-ASCII header values delivered with the wrong encoding.
- Generated requests sent with a different `Host` than the schema fetch.

#### WSGI applications

- Flask-RESTX error responses such as `abort(404)` and 405 raised as internal errors.

#### WFC authentication

- Operations answering 401 never escalating to the next user.
- Expired tokens never refreshed when the auth document lists several users.

#### Request serialization

- Array and object cookie parameters dropped instead of sent.
- Header and cookie booleans and nulls sent as Python literals instead of `true` / `false` / `null`.
- XML and `text/plain` body booleans and nulls sent as Python literals instead of `true` / `false` / `null`.

#### Coverage phase

- Crashing on parameters and bodies whose schema is written as a boolean.
- Generated header value replaced by a security scheme spelling the same header differently.
- Generated header value replaced by a path-level parameter spelling the same header differently.
- Negative cases treating valid query, header and path values as invalid data.
- Positive cases emitted when a required parameter has no satisfiable value.
- Empty string from a path parameter's `enum` collapsing the URL segment.
- Required headers, query and cookie parameters dropped from negative cases.
- No positive cases generated for `allOf` of two disjoint `contains`.
- Unsatisfiable schema error when an `allOf` branch forbids a required property with `false`.
- Positive cases sending a `Content-Type` header value its own schema rejects.

#### Schema handling

- Malformed operation or `responses` node crashing operation counting.
- Malformed operation, `requestBody`, `content`, media type, or `security` nodes aborting the run.
- Malformed `components`, path item `parameters`, or non-object reference targets aborting the run.
- Operation-level parameters ignored when a path item declares the same name and location.
- Malformed `servers` URL templates aborting the run at startup instead of reporting a schema error.
- Swagger 2.0 body parameters written as a boolean schema crashing.
- Specification extensions such as `x-codegen-contextRoot` beside the path templates crashing.
- One unresolvable media type dropping an operation whose other media types resolve.
- Unresolvable reference when a `$ref` and a sibling keyword point at the same target.

#### False positives

- `negative_data_rejection` for an empty array or string the schema admits.
- `negative_data_rejection` for read-only properties a server ignores instead of rejecting.
- `negative_data_rejection` for operations whose `security` lists alternative requirements.
- `negative_data_rejection` and `missing_required_header` for 415 responses to requests without `Content-Type`.
- `positive_data_acceptance` when `type` lists `null` but `enum` omits it.
- `positive_data_acceptance` for `nullable` / `x-nullable` fields whose `enum` omits null.
- `positive_data_acceptance` for `allOf` mixing `items` with a sibling branch's `prefixItems`.

#### Others

- `--report json` missing from the list of written reports in the run summary.
- `UnicodeEncodeError` when the output encoding cannot represent status glyphs, such as CP1252 on Windows.
- `allow-extra-parameters = false` ignored for request bodies in the fuzzing phase.
- Credentials in attached short options (`-aUSER:PASS`, `-HAuthorization: ...`) leaking into report command lines.
- Run hanging forever when one report path is rejected and another report is enabled.
- Stray traceback and lost crash report when concurrent runs share a `.schemathesis` directory.
- Checks disabled in a config file staying disabled when selected via `--checks`, including `--checks all`.
- `st replay` reporting sanitized crash files as fixed and deleting them.
- Stateful reproduce chain printing every step with the failing step's request headers.
- Accept `base_url_mismatch`, `unsupported_regex`, `unresolvable_reference` in `[warnings]`, and report invalid warning names clearly.
- Warn about an unsupported `pattern` dropped from a request parameter or body.
- Custom CLI handler errors at shutdown crashing the run instead of being reported.

## [4.26.0](https://github.com/schemathesis/schemathesis/compare/v4.25.2...v4.26.0) - 2026-09-07

### :rocket: Added

- Negative coverage case that omits a request body the operation declares required.
- Apollo Federation subgraph support: `_entities` and `_service` stay out unless filters select them.
- `base_url_mismatch` warning when every response is 404 and `--url` omits the schema's base path.
- `unresolvable_reference` warning listing the parameters and responses skipped over a missing schema component.
- Try each user in a WFC auth document, moving on from the ones an operation rejects.
- `--max-time` stops `st run` after the given number of seconds.
- `--auth-wfc` and `--auth-wfc-user` for Web Fuzzing Commons auth files.
- `--report json` writes the run's verdict as one JSON document.
- Support for `state` in the ASGI lifespan scope.

### :wrench: Changed

- Drop `starlette-testclient` and `starlette` dependencies.
- ASGI application state persists between generated test cases.
- ASGI lifespan shutdown runs per pytest test, or at process exit outside pytest.
- The operation serving the loaded schema stays out of testing unless filters select it.

### :racing_car: Performance

- ~100 ms less overhead in each examples, coverage, and fuzzing phase.
- Single event loop shared by ASGI applications, with one lifespan cycle per test.

### :bug: Fixed

#### ASGI applications

- Incompatibility with `anyio` 4.15.
- `HEAD` operations failing with an internal `AttributeError`.
- Applications that do not implement the lifespan protocol failing with a `TypeError`.
- Applications that reject the lifespan scope, such as Django, failing with a `ValueError`.
- Requests served after the application reports a failed startup.
- Lifespan failures after startup or after shutdown completes going unreported.
- Lifespan not started while fetching the schema.
- IPv6 and userinfo base URLs rejected.
- `session` passed to `case.call()` ignored.
- Request timeouts ignored, leaving a hung handler unbounded.
- Django's `ALLOWED_HOSTS` rejection reported without an explanation.

#### WSGI applications

- Raw multipart bodies sent with an unparsable `Content-Type`.
- Binary form properties not sent as file parts.
- `multipart/mixed` request bodies sent as an empty payload.

#### WFC authentication

- `authTemplate` not merged into each entry when loading auth files.
- The first entry not selected when no `user` is configured, as documented.
- Token fetch failures disabling auth for the whole run instead of retrying after a cooldown.
- Login endpoints that specify neither `token` nor `expectCookies` rejected, ignoring the returned cookies.
- Login endpoints that redirect after sign-in rejected, ignoring the cookies they set.

#### Data generation

- No test cases generated for schemas with `not` over `patternProperties`.
- No values generated for strings that several `pattern`s must match at once.
- Generation failing for an OpenAPI 3.0 `pattern` that names a capture group.
- Empty strings generated for query parameters declaring `allowEmptyValue: false`. [#4574](https://github.com/schemathesis/schemathesis/issues/4574)
- Boolean and null example values in query and path sent as Python literals, and optional nulls sent instead of omitted.
- Delimited query and path array items sent as Python literals instead of `true` / `false` / `null`.
- Optional query parameters generated as `null` sent instead of omitted.
- OpenAPI 3.1 `contentMediaType: application/octet-stream` form fields not sent as file uploads.
- Request bodies declared with a media range like `application/*+json` sent without a concrete `Content-Type`.
- Crash on repeat runs when an operation's request body declares several media types.
- GraphQL scalars with no registered strategy misreported in some generation modes.

#### Coverage phase

- Emitting objects for `allOf` requiring a property no branch combination admits.
- Treating `allOf` branches naming `integer` and `number` as unsatisfiable.
- Emitting valid values as `anyOf`/`oneOf` violations for branches with `$ref` siblings.
- Emitting valid values as `items` violations for arrays declaring `prefixItems`.
- Ignoring `prefixItems` when building array cases for OpenAPI 3.1 operations.
- Dropping a required name `properties` does not declare from generated array items.
- Emitting properties whose names `propertyNames` rejects.
- Emitting a `multipleOf` value outside the float bound `minimum` and `maximum` pin.
- Emitting a single-item array that exceeds `maxContains`.

#### Schema handling

- A path item or `responses` that is not an object reported as a generic parsing failure.
- Header parameters written as a boolean schema crashing data generation.
- XML bodies whose schema is written as a boolean crashing serialization.
- Malformed `servers` URL templates crashing instead of reporting a schema error.
- `$ref` values that name no readable file crashing instead of reporting an unresolvable reference.
- Response keys that are not status code patterns crashing response matching.
- Unresolvable `$ref` in an optional parameter or required body rejecting the operation.
- Unresolvable `$ref` in a response schema rejecting the operation.
- `openapi` versions with a suffix, such as `3.1.0-custom`, rejected.
- Non-object vendor extension values inside `responses`, such as `x-note: null`, rejected.

#### False positives

- `ignored_auth` for APIs that reject unauthenticated requests with 403.
- `negative_data_rejection` for example header and cookie values.
- `negative_data_rejection` for GraphQL when captured identifiers replaced the violating argument.
- `negative_data_rejection` for GraphQL arguments that declare a default value.
- `negative_data_rejection` for non-numeric query and path parameters whose serialized value is valid. [#4600](https://github.com/schemathesis/schemathesis/issues/4600)
- `unsupported_method` when a secured operation answers 401 or 403 before routing.

#### Others

- False negative `unsupported_method` for 404 responses on paths whose parameters are pinned.
- Detect `ignored_auth` bypasses in APIs that accept any well-formed bearer or basic credentials.
- Send requests without credentials when `security` accepts unauthenticated access via `{}`.
- Response schemas validated against undocumented content types.
- Write-only property violations in responses reported as `{} is not allowed`.
- Read-only property violations in requests reported as a valid value of its type.
- `negative_data_rejection` message omitting parameter names when several parameters are mutated. [#4600](https://github.com/schemathesis/schemathesis/issues/4600)
- `positive_data_acceptance` extra-properties hint shown when the server rejects a declared field.
- Stateful phase crashing when two links produce the same transition name.
- Several boundaries used in the reproduce cURL for multipart request bodies.
- Zero scenarios run when `st fuzz` startup outlasts `--max-time`.

## [4.25.2](https://github.com/schemathesis/schemathesis/compare/v4.25.1...v4.25.2) - 2026-08-24

### :wrench: Changed

- NDJSON report spells phase names and skip reasons as machine tokens (`stateful`, `not_applicable`).

### :bug: Fixed

- NDJSON report omitting each failure's title, severity and operation.
- Credentials from `--header`, `--auth`, `--proxy` and the schema URL stored unsanitized in the recorded command.
- Missing Allure entry in the `Reports` section of the CLI summary.
- Coverage phase emitting a `pattern`-matching string as a `multipleOf` violation for union types.
- Coverage phase emitting a value two `oneOf` branches admit when one keeps keywords beside `$ref`.
- Coverage phase ignoring keywords beside `$ref` when generating values.
- Coverage phase ignoring `patternProperties` entries matching a declared property name.

## [4.25.1](https://github.com/schemathesis/schemathesis/compare/v4.25.0...v4.25.1) - 2026-08-24

### :rocket: Added

- Support for validating `httpx2` responses in `Case.validate_response`.

### :wrench: Changed

- Suggest the server URL declared in the schema when the missing `base_url` error fires.
- Mention `warnings.fail-on` in the `--warnings` help text.

### :bug: Fixed

#### Coverage phase

- Keeping `false` for `const: 0` (and vice versa) when intersecting allowed values.
- Emitting branch values that ignore a sibling `anyOf`/`oneOf`/`allOf` or the keywords beside them.
- Emitting objects without a name one `allOf` branch requires and another forbids.
- Duplicate positive cases for schemas combining `anyOf`/`oneOf` with keywords beside them.
- Emitting a property's `const` that the rest of its schema rejects.
- Emitting a `oneOf` value a second branch admits under the operation's draft.
- Emitting `enum`/`const` members the operation's draft rejects.
- Emitting `example`/`default` values the operation's draft rejects.
- Judging `anyOf`/`oneOf` branch values against the parent in the wrong draft.
- Crashing on `multipleOf` beside a numeric bound past 28 significant digits.
- Emitting `multipleOf` steps no float can carry, landing back on the excluded bound.
- Numeric `exclusiveMinimum`/`exclusiveMaximum` overriding a tighter `minimum`/`maximum` instead of combining.
- Integer boundary values emitted as floats when the bound is written like `7.0`.
- Integer steps past float bounds taken in binary, not the decimal the validator reads.
- Emitting an excluded integer bound when `minimum`/`maximum` repeats a large float `exclusiveMinimum`/`exclusiveMaximum`.
- Emitting a float as a type violation for `integer` when `number` is allowed too.
- Emitting a non-multiple for `multipleOf` past 2^53.
- Emitting `inf` as a violation of a bound at the largest float.
- Generating non-integer values for integers with a fractional `multipleOf`.
- Dropping every value of a type when another type's container template cannot be built.
- Ignoring `additionalProperties` for required names absent from `properties`.
- Exceeding `maxProperties` when covering a property the template omits.
- Emitting an optional object property whose schema requires a name it forbids.
- Emitting a non-object as a `minProperties` violation for untyped schemas.
- Dropping properties named `if`, `then`, `else`, or `not` from nested templates.
- Generating no positive cases for objects with an ungeneratable property.
- Crashing on a `pattern` whose `minLength` exceeds the generation buffer.
- Emitting values for strings, alone or as properties, whose `minLength` exceeds `maxLength`.
- Omitting string parameters with a very large `maxLength`.
- Crashing on a `pattern` whose `minLength` exceeds `maxLength`.
- Crashing on a `minItems`/`minProperties` past the generation buffer beside a combinator.
- Filling a large `minItems`/`minProperties` floor past a smaller ceiling.
- Hanging on a `maxProperties` past the generation buffer.
- Crashing on a large `minItems` without `items`, and building arrays past the generation buffer.
- Crashing on a `minProperties` past the generation buffer.
- Spending a minute on a `minProperties` in the hundreds and then emitting nothing.
- Sending empty array and object path parameters that blank the path segment.
- Repeating requests when different generated values serialize identically.
- Ignoring header and cookie `example`/`default` values with non-alphanumeric characters.
- Skipping body examples that name a `readOnly` field.
- Reusing generated values across operations whose `$ref` targets differ.

#### False positives

- `positive_data_acceptance` for values with a sibling `anyOf`/`oneOf` in the coverage phase.
- `negative_data_rejection` for `format: float` bounds a single-precision server cannot distinguish.
- `negative_data_rejection` for numeric bounds past 2^53 in the coverage phase.
- `negative_data_rejection` for bodies whose schema declares a `format` anywhere.

#### Others

- Report a `minItems`/`minProperties` past the generation buffer as a schema error instead of a health check.
- Non-body parameters with `anyOf`/`oneOf`/`$ref` schemas losing their `null` branch to the default string type.
- Object values for query parameters declared with `anyOf`/`oneOf` serialized as their property names.

## [4.25.0](https://github.com/schemathesis/schemathesis/compare/v4.24.3...v4.25.0) - 2026-08-21

### :rocket: Added

- Report filter expressions that match no API operations, with the closest match as a suggestion.
- `allow_header_conformance` check comparing the `Allow` header against the methods declared in the schema.

### :bug: Fixed

#### Data generation

- Slow generation for a grouped or anchored `pattern` under a length bound.
- Generation hanging on a `pattern` whose repeated group cannot fit an exact length bound.
- Strings longer than a single-character `pattern` like `^[a-z]$` allows when `maxLength` is set.
- Values violating a `pattern` with possessive quantifiers like `0++0` when a length bound is set.
- Internal error generating values for a `pattern` naming characters outside `generation.codec`.
- Generate values for patterns using Unicode property escapes like `\p{L}`.
- Generate values for patterns using named capture groups like `(?<name>...)`.
- Generate values for the other `anyOf` branches when one names an ungeneratable `pattern`.
- Keep a `pattern` the API enforces when Python cannot read it.
- Honor `format` when generating string values for Open API 3.1.
- Generate `hostname` and `idn-hostname` values that validators accept.
- Generate string values satisfying every `pattern` and `format` in a conjunction.
- Generate strings honoring `contentEncoding` and `contentMediaType` under Draft 7.
- Generate sendable header and cookie values for schemas with keywords beyond `type`.
- Generate valid data for `oneOf` / `anyOf` branches whose `discriminator` property is nullable.
- Unsatisfiable negative tests for operations whose path parameters have no constraint to violate.
- Name the API operation that cannot be generated when its schema is unsatisfiable.
- Hypothesis warning about an overly large representation when generating unrestricted JSON values.
- Send `true`/`false`/`null` for booleans and nulls nested in array query parameters.
- Negative test data differing between runs, and sometimes failing to generate, for the same seed.
- Bodies exceeding `maxProperties` when a captured resource value is injected.

#### Schema handling

- Resolve a reference naming the schema's own `$id` in place, without fetching it.
- Schema error on references inside a schema whose `$id` is a bare fragment like `#/definitions/text`.
- Intermittent "Path parameter is not defined" on specs split across many external files. [#4414](https://github.com/schemathesis/schemathesis/issues/4414)
- Report schemas rejected by their JSON Schema draft as a schema error.
- Report a `pattern` the validator cannot compile as an invalid regular expression.
- Internal warning text shown for unreadable `patternProperties` regexes and patterns containing a quote.
- Run aborting with an internal error on non-string parameter names like `true`.
- Internal error on truncated runtime expressions like `$response.` in Open API links.
- Read unquoted `on`, `off`, `yes` and `no` in YAML documents as strings, per YAML 1.2.

#### Coverage phase

- Stalling and using gigabytes on a `pattern` with optional parts and `maxLength`.
- Endless recursion and runtime errors on reference cycles through `allOf`, `oneOf`, or `anyOf`.
- Rewriting booleans in a schema's own example into strings for every later case.
- Generating Unicode characters where the validator reads `\d` and `\w` as ASCII.
- Generating `null` for nullable schemas an `allOf` sibling restricts to objects.
- Emitting nothing for `allOf` schemas with no equivalent flat form.
- Dropping `required` from `allOf` branches that sit beside an unresolved `$ref`.
- Ignoring constraints beside a single-branch `allOf`, like `additionalProperties: false`.
- Sending read-only properties an `allOf` sibling forbids.
- False positive `positive_data_acceptance` for values a sibling `not` excludes.
- Ignoring constraints beside `anyOf` / `oneOf` in bodies, like `items` or `additionalProperties`.
- Spurious tracebacks printed on exit after interruption.
- Skipping a path parameter's only negative value, leaving the operation without negative cases.
- Dropping the remaining wrong-type cases for a parameter once one type had no violation to send.
- Generation hanging on a `maxLength` violation for a pattern whose repeated group spans two lengths.
- Missing negative cases for parameter combinations when a parameter's schema uses `$ref`. [#4499](https://github.com/schemathesis/schemathesis/issues/4499)
- False positive `unsupported_method` when a templated path returns 404 instead of 405. [#4503](https://github.com/schemathesis/schemathesis/issues/4503)

#### Others

- Internal error filtering GraphQL operations by `operation-id`.
- Ignoring phase-level config like `phases.fuzzing.generation.modes`.
- False positive `positive_data_acceptance` for `not` clauses in schemas using references.
- False positive `positive_data_acceptance` for credential-granting operations answering 400 or 422.
- Runtime error in `negative_data_rejection` for empty array path parameters.
- Disable unlisted custom checks when `--checks` selects only specific checks.
- `--suppress-health-check` with a subset of checks re-enabling the rest in stateful tests.
- Report oversized minimum examples as a health check failure on recent Hypothesis versions.
- Stop worker threads when the event stream is abandoned instead of running the phase to the end.
- `RuntimeError: generator ignored GeneratorExit` when an interrupt arrives while the event stream closes.

### :racing_car: Performance

- New data generation engine: up to 2x faster fuzzing and coverage on large schemas.
- Up to 8x lower peak memory on large schemas. [#4305](https://github.com/schemathesis/schemathesis/issues/4305)
- Cache canonical schema forms and generation strategies across operations.
- Coverage phase peak memory on large schemas cut from gigabytes to hundreds of megabytes.
- Coverage phase up to 7x faster on schemas reusing the same `pattern` across operations.
- Coverage phase up to 13x faster on `pattern` strings with `maxLength` above 8192.
- Coverage phase skips repeating a value generation attempt that already came up empty.
- Coverage phase up to 1000x faster on large arrays whose items carry a `pattern`.
- Coverage phase up to 9x lower peak memory and 4x faster on arrays with `maxItems` above 15.
- Coverage phase up to 40x lower peak memory on operations with large deeply nested request bodies.
- Link injection up to 8x faster on schemas where inference finds many links per response.
- Coverage phase up to 2x faster on schemas with many shared component definitions.
- Response conformance failures up to 15x faster to report on schemas with many definitions.
- Coverage phase up to 100x faster on `pattern` strings whose quantifier sits inside a group.
- Coverage phase up to 9x faster on schemas with a `pattern` no value can violate.
- Coverage phase up to 8x faster on schemas whose string parameters accept any text.
- Coverage phase up to 30x faster on `pattern` strings with a high `minLength`.
- Coverage phase up to 10x faster generating wrong-type values for query, path and header parameters.
- Up to 7x lower memory use building state machines for schemas with thousands of links.

### :wrench: Changed

- Drop the `hypothesis-jsonschema` dependency.

## [4.24.3](https://github.com/schemathesis/schemathesis/compare/v4.24.2...v4.24.3) - 2026-07-26

### :racing_car: Performance

- Faster strategy construction for `string`, `integer`, and `anyOf` schemas.

### :wrench: Changed

- **INTERNAL**: Data generation for `string`, `integer`, and `anyOf` schemas built from the `jsonschema-rs` canonical form.

## [4.24.2](https://github.com/schemathesis/schemathesis/compare/v4.24.1...v4.24.2) - 2026-07-22

### :bug: Fixed

- `positive_data_acceptance` hint counting properties declared under `allOf`/`anyOf`/`oneOf` as undocumented.
- Fuzz dictionaries and body overrides not applied to fields behind `$ref`. [#4350](https://github.com/schemathesis/schemathesis/issues/4350)
- `config.*.update()` ignoring invalid values and resetting flags it was not given.

## [4.24.1](https://github.com/schemathesis/schemathesis/compare/v4.24.0...v4.24.1) - 2026-07-21

### :bug: Fixed

- Fuzz dictionaries not applied to body fields nested under `oneOf`/`anyOf`/`allOf` or `if`/`then`/`else`. [#4347](https://github.com/schemathesis/schemathesis/issues/4347)

### :wrench: Changed

- **INTERNAL**: Canonicalization for `enum`, `const`, and bare `type` schemas moved to `jsonschema-rs`.

## [4.24.0](https://github.com/schemathesis/schemathesis/compare/v4.23.0...v4.24.0) - 2026-07-19

### :rocket: Added

- Dynamic token authentication support for OAuth2 and OpenID Connect security schemes.
- Reactive auth refresh: refetch the token and replay a request on configured statuses (`auth.dynamic.openapi.<scheme>.retry-on`, `@schemathesis.auth(retry_on=[401])`).

### :bug: Fixed

- Report dynamic authentication token-fetch failures without duplicated text or an internal traceback.
- Explain `401`/`403` responses from a dynamic authentication token endpoint as rejected credentials.
- Crash `dictionary changed size during iteration` with multiple workers under free-threaded Python.
- Crash on schemas embedding a JSON Schema resource that declares its own `$schema` dialect.
- False positive `positive_data_acceptance` for required array query parameters generated as empty.
- False positive `negative_data_rejection` for body schemas with `additionalProperties: false`. [#4332](https://github.com/schemathesis/schemathesis/issues/4332)
- Generation error for request bodies with `prefixItems` in OpenAPI 3.1 schemas.
- Crash `Cannot sample from a length-zero sequence` for array `items` with an empty `enum`.
- False positive `positive_data_acceptance` for array `items` with `enum` entries violating the item schema.
- Undercounted stateful link totals for schemas sharing a response definition across operations.
- Operations with unresolvable `$ref`s silently skipped when dependency ordering applies.
- Dependent operations tested before the operations they depend on finish when running with multiple workers.
- False `missing_deserializer` warning for media types whose own schema is unstructured.
- Skip reasons in the summary borrowed from operations that were tested in another phase.

### :wrench: Changed

- Configuration errors shown without a traceback, under a `Configuration Error` heading.
- Group the `missing_deserializer` warning by media type, one line per operation.
- Report why operations were skipped: disabled phases, failure limit, interruption, or time limit.

## [4.23.0](https://github.com/schemathesis/schemathesis/compare/v4.22.4...v4.23.0) - 2026-07-16

### :rocket: Added

- Reuse literal values from the application's Python source during generation. Disable via `analysis.constants.enabled`.
- Web Fuzzing Commons authentication via `[auth.wfc]`.
- Automatic `429` retries honoring the `Retry-After` header with `--rate-limit=auto`. [#1722](https://github.com/schemathesis/schemathesis/issues/1722)
- `checks.response_schema_conformance.validate-formats` to disable `format` validation in response checks. [#2481](https://github.com/schemathesis/schemathesis/issues/2481)

### :bug: Fixed

- False positive `positive_data_acceptance` for arrays with `contains`/`minContains`/`maxContains` in the coverage phase.
- False positive `positive_data_acceptance` for objects with `dependentRequired`/`dependentSchemas` in the coverage phase.
- False positive `negative_data_rejection` for objects combining `additionalProperties` with matching `patternProperties`.
- False positive `positive_data_acceptance` for path integers at the schema minimum. [#4312](https://github.com/schemathesis/schemathesis/issues/4312)
- Integers generated outside the range implied by `format: int32`/`int64`. [#593](https://github.com/schemathesis/schemathesis/issues/593)
- Internal error on responses declaring an unknown or invalid charset.
- Generation error for numbers combining `multipleOf` with `minimum` and `maximum` in the coverage phase.
- False positive `negative_data_rejection` for `const` and `propertyNames` under Open API 3.0 in the coverage phase.
- Integers just below the `int64` minimum accepted during schema validation.

### :rocket: Performance

- Cache for GraphQL schema processing.

## [4.22.4](https://github.com/schemathesis/schemathesis/compare/v4.22.3...v4.22.4) - 2026-07-08

### :bug: Fixed

- False positive `use_after_free` when `PUT` re-creates a resource after `DELETE`. [#4286](https://github.com/schemathesis/schemathesis/issues/4286)

### :rocket: Performance

- `jsonschema-rs` upgraded to 0.47.0 with better validator build performance.

## [4.22.3](https://github.com/schemathesis/schemathesis/compare/v4.22.2...v4.22.3) - 2026-07-02

### :bug: Fixed

- Intermittent internal traceback for arrays requiring items that can never be generated. [#4282](https://github.com/schemathesis/schemathesis/issues/4282)

## [4.22.2](https://github.com/schemathesis/schemathesis/compare/v4.22.1...v4.22.2) - 2026-07-02

### :wrench: Changed

- Response schema conformance failures name the matched response status code. [#4272](https://github.com/schemathesis/schemathesis/issues/4272)

### :bug: Fixed

- False positive `negative_data_rejection` for boolean query parameters mutated to coercible objects. [#4254](https://github.com/schemathesis/schemathesis/issues/4254)

## [4.22.1](https://github.com/schemathesis/schemathesis/compare/v4.22.0...v4.22.1) - 2026-07-01

### :bug: Fixed

- False positive `negative_data_rejection` when a `before_call` hook overwrites an invalid parameter with a valid value. [#4277](https://github.com/schemathesis/schemathesis/issues/4277)

## [4.22.0](https://github.com/schemathesis/schemathesis/compare/v4.21.10...v4.22.0) - 2026-06-30

### :rocket: Added

- Class-based checks that run per response and once after the whole run. [#1147](https://github.com/schemathesis/schemathesis/issues/1147), [#1689](https://github.com/schemathesis/schemathesis/issues/1689)
- Record failing cases as crash files and replay them with `st replay`. [#3006](https://github.com/schemathesis/schemathesis/issues/3006)

### :wrench: Changed

- Drop the `junit-xml` dependency; generate JUnit reports with the standard library.
- Drop the `tenacity` dependency in favor of the standard library.
- Drop the unnecessary `httpx` dependency.

### :bug: Fixed

- False positive `positive_data_acceptance` for `format: float` numbers near `exclusiveMinimum`/`exclusiveMaximum`. [#4267](https://github.com/schemathesis/schemathesis/issues/4267)
- Crash for multipart `format: binary` bodies in `positive_data_acceptance`. [#4268](https://github.com/schemathesis/schemathesis/issues/4268)
- Sporadic `Internal Error` crash during schema loading.

## [4.21.10](https://github.com/schemathesis/schemathesis/compare/v4.21.9...v4.21.10) - 2026-06-20

### :bug: Fixed

- False positive `negative_data_rejection` for boolean query/path parameters in the coverage phase. [#4254](https://github.com/schemathesis/schemathesis/issues/4254)
- False positive `negative_data_rejection` when an API key is sent as a query parameter. [#4254](https://github.com/schemathesis/schemathesis/issues/4254)
- False positive `negative_data_rejection` for boolean query/path parameters in the fuzzing phase. [#4254](https://github.com/schemathesis/schemathesis/issues/4254)

## [4.21.9](https://github.com/schemathesis/schemathesis/compare/v4.21.8...v4.21.9) - 2026-06-19

### :bug: Fixed

- Encode spaces in path parameters as `%20` instead of `+`. [#4252](https://github.com/schemathesis/schemathesis/issues/4252)

## [4.21.8](https://github.com/schemathesis/schemathesis/compare/v4.21.7...v4.21.8) - 2026-06-16

### :bug: Fixed

- False positive response schema validation for nullable enums (`type: [..., "null"]` with `enum`). [#4249](https://github.com/schemathesis/schemathesis/issues/4249)

## [4.21.7](https://github.com/schemathesis/schemathesis/compare/v4.21.6...v4.21.7) - 2026-06-15

### :bug: Fixed

- False positive `positive_data_acceptance` for array parameters with a percent-encoded `,`/`|` separator. [#4246](https://github.com/schemathesis/schemathesis/issues/4246)

### :racing_car: Performance

- Faster stateful dependency analysis on large schemas.

## [4.21.6](https://github.com/schemathesis/schemathesis/compare/v4.21.5...v4.21.6) - 2026-06-14

### :bug: Fixed

- Infer stateful links for path parameters named after their collection (e.g. `/sessions/{session}`).

### :racing_car: Performance

- Faster dependency analysis on large schemas.

## [4.21.5](https://github.com/schemathesis/schemathesis/compare/v4.21.4...v4.21.5) - 2026-06-11

### :bug: Fixed

- False positive `negative_data_rejection` for array path parameters serializing to a valid comma-joined value. [#4240](https://github.com/schemathesis/schemathesis/issues/4240)

## [4.21.4](https://github.com/schemathesis/schemathesis/compare/v4.21.3...v4.21.4) - 2026-06-09

### :bug: Fixed

- False positive `negative_data_rejection` with a globally-registered `@schemathesis.auth` handler setting a cookie. [#4236](https://github.com/schemathesis/schemathesis/issues/4236)

## [4.21.3](https://github.com/schemathesis/schemathesis/compare/v4.21.2...v4.21.3) - 2026-06-09

### :bug: Fixed

- False positive `negative_data_rejection` when using `@schemathesis.auth` with a cookie security scheme. [#4236](https://github.com/schemathesis/schemathesis/issues/4236)
- False positive `ignored_auth` when a custom auth handler sets cookies via request headers. [#4236](https://github.com/schemathesis/schemathesis/issues/4236)

## [4.21.2](https://github.com/schemathesis/schemathesis/compare/v4.21.1...v4.21.2) - 2026-06-09

### :bug: Fixed

- Response cookies leaking between generated test cases, causing false authentication failures.

## [4.21.1](https://github.com/schemathesis/schemathesis/compare/v4.21.0...v4.21.1) - 2026-06-06

### :bug: Fixed

- Missing boundary negative in the coverage phase for boolean `exclusiveMinimum` / `exclusiveMaximum`.
- `UnicodeEncodeError` when failure or error output contains lone Unicode surrogate characters. [#4229](https://github.com/schemathesis/schemathesis/issues/4229)

## [4.21.0](https://github.com/schemathesis/schemathesis/compare/v4.20.3...v4.21.0) - 2026-06-01

### :rocket: Added

- Chain GraphQL operations on non-`id` identifiers (`fullPath`, `slug`, ...) in stateful and fuzzing phases.

### :racing_car: Performance

- Much lower peak memory and faster validation for schemas with very large `maxLength` / `maxItems`.
- Cache failed validator builds to avoid recompiling invalid patterns from large `maxLength` / `maxItems` values.
- Update `hypothesis-graphql` to `0.13.0` that brings up to 180x performance improvements for deeply nested GraphQL schemas.
- Update `harfile` to `0.5.0` for slightly better performance.
- Lower memory usage in long stateful runs.
- Faster, lower-memory stateful state machine construction for large schemas.

### :bug: Fixed

- Excessive re-runs in stateful testing against APIs with mutable state.
- Stateful testing restarting on a single transient transport failure (e.g. dropped connection).
- Semantic value substitution overwriting `const` / `enum` fields with invalid data.

### :wrench: Changed

- Mine `additionalProperties: false` from Pydantic `extra_forbidden` errors and the `exception_detail` validation envelope.

## [4.20.3](https://github.com/schemathesis/schemathesis/compare/v4.20.2...v4.20.3) - 2026-05-29

### :racing_car: Performance

- Skip coverage generation for header and cookie parameters whose `pattern` requires a non-alphanumeric character.
- Faster operation ordering and case traversal in stateful testing for schemas with many operations.

### :bug: Fixed

- `Fuzzing` phase marked as failed without any reported failure. [#4209](https://github.com/schemathesis/schemathesis/issues/4209)
- Generate maximum-length boundary cases for unanchored multi-part `pattern`s with `maxLength`.
- Display the actual response time in milliseconds in `max_response_time` failures.

## [4.20.2](https://github.com/schemathesis/schemathesis/compare/v4.20.1...v4.20.2) - 2026-05-28

### :wrench: Changed

- Re-raise original server exceptions in WSGI apps for distinct error deduplication. [#1289](https://github.com/schemathesis/schemathesis/issues/1289)

### :racing_car: Performance

- Skip coverage generation for path parameters whose `pattern` requires `/`, `{`, or `}`.
- Skip unsatisfiable object-type coverage variants for path parameters.

## [4.20.1](https://github.com/schemathesis/schemathesis/compare/v4.20.0...v4.20.1) - 2026-05-26

### :racing_car: Performance

- Skip coverage boundary-length variants that are structurally impossible for the declared `pattern`.

### :bug: Fixed

- Apply `tls-verify` and `tls-cert` to dynamic auth token requests. [#4199](https://github.com/schemathesis/schemathesis/issues/4199)

## [4.20.0](https://github.com/schemathesis/schemathesis/compare/v4.19.0...v4.20.0) - 2026-05-24

### :rocket: Added

- Override server variable defaults via `[servers.variables]` in config. [#4166](https://github.com/schemathesis/schemathesis/issues/4166)
- Form-encoded payloads for dynamic auth via `payload_content_type`. [#4167](https://github.com/schemathesis/schemathesis/issues/4167)

### :racing_car: Performance

- ~50% lower coverage-phase wall on definition-heavy schemas.
- Cache repeated computations during the coverage phase.
- Faster schema bundling for specs with recursive references.

### :bug: Fixed

- Emit an all-valid object baseline for `properties` declared next to a non-object `type`.
- Populate nested object templates referenced via `$ref` instead of generating `null`/`{}`.
- Honor `servers[]` declared at path-item and operation scopes. [#4166](https://github.com/schemathesis/schemathesis/issues/4166)
- Restore per-property negatives in coverage phase when an unsatisfiable optional property would otherwise sink the template draw.
- Emit `minLength` negatives for string schemas whose `pattern` requires more characters than `minLength - 1`.
- Emit `minLength`/`maxLength` negatives for string schemas whose `format` (e.g. `email`, `uuid`) makes the bounded length unsatisfiable.
- Cover the `enum` / `const` keywords when entries violate the declared `type` by emitting each entry as a negative case.
- Set `Content-Type: application/json` on JSON-serialized nested `multipart/form-data` parts.
- Emit a non-empty alphabetic string (e.g. `AAA`) as the string-type negative for non-string parameters so `?q=` no longer collapses to absent on the wire.
- Skip report aggregation for crashed xdist workers instead of failing the whole controller with `AttributeError`.
- Emit `maxLength` negatives for string schemas whose `format` makes the exact length unsatisfiable when `maxLength` exceeds 100.
- False positive `negative_data_rejection` for integer `enum` entries under `type: integer` / `type: number`.

## [4.19.0](https://github.com/schemathesis/schemathesis/compare/v4.18.5...v4.19.0) - 2026-05-19

### :rocket: Added

- Stateful tests damp reuse of extracted values from unreliable API links.
- Reuse response field values across operations without an inferred producer-consumer link.
- Persist error-feedback, auth, and 405 discoveries to `.schemathesis/`; probing replays them to skip rediscovery.
- Fuzz dictionaries: sample curated values during generation via `[dictionaries.<name>]` and `[generation.dictionaries]`. [#2121](https://github.com/schemathesis/schemathesis/issues/2121)
- Override body fields via `[parameters]` with `body.<jsonpath>` keys.

### :racing_car: Performance

- Bound hypothesis-jsonschema caches; ~35% lower coverage-phase peak memory on long-running schemas.
- Cache schema generation across operations during the coverage phase.

### :bug: Fixed

- Schema loading crash for external `$ref` paths containing URI-reserved characters (e.g. `paths/{id}/op.yaml`). [#4152](https://github.com/schemathesis/schemathesis/issues/4152)
- Out-of-memory in coverage phase on wide, deeply-nested OpenAPI schemas (e.g. AWS Glue, Microsoft Graph).
- Surface a clean schema error for body `$ref` strings without a `/` separator.
- Crash when `--report-allure-path` (or `reports.allure.path`) cannot be used as a filesystem path.
- `RecursionError` in coverage phase on multi-branch `allOf` schemas that `canonicalish` cannot simplify.
- Restore stateful chain coverage for foreign-key consumers whose target resource is produced by another operation.
- Serialize Swagger 2.0 nested array-of-array query parameters using each level's `collectionFormat`.
- Emit empty-array negatives for `minItems: 1` arrays when `items` is unsatisfiable.
- Emit string-too-long negatives for `maxLength` thresholds between 32 KB and 1 MB.
- Emit null variants for optional-nullable properties absent from the body template.
- Cover properties inherited via `allOf` when a sibling property uses a bundled `$ref`.
- Emit `maxItems` negatives for `uniqueItems: true` arrays whose `items.enum` domain is exhausted.
- Constrain Swagger 2.0 array query parameters with top-level `enum` to that domain via `items.enum`.
- Cover sibling properties when one optional property has a self-contradicting schema.
- Cover array properties when `items` is declared without `type: array`.
- Emit `maxLength` negatives even when the schema's `pattern` is intrinsically unsatisfiable.
- Emit `pattern` negatives for header and cookie parameters.
- Runtime Error in negative generation for FastAPI `Optional[Enum]` query parameters (`anyOf` with `$ref` and sibling `enum`).
- Serialize nested-object multipart form-data parts as JSON instead of Python `repr`.
- False positive `positive_data_acceptance` for body schemas with `additionalProperties: false` inherited via `allOf`.
- False positive `positive_data_acceptance` for `maxItems: 0` arrays whose `items` schema is satisfiable.
- False positive `positive_data_acceptance` for `not` clauses whose violations breach other outer constraints.
- False positive `positive_data_acceptance` when a discriminator branch references a polymorphic schema.
- False positive `positive_data_acceptance` when sibling `oneOf`/`anyOf` constraints reference bundled `$ref` schemas.

## [4.18.5](https://github.com/schemathesis/schemathesis/compare/v4.18.4...v4.18.5) - 2026-05-13

### :wrench: Changed

- Render `negative_data_rejection` mutation descriptions cleanly: no trailing `at`, readable original values.

### :bug: Fixed

- Runtime Error on hook-driven revalidation of OpenAPI 3.1 parameters with `prefixItems`. [#4099](https://github.com/schemathesis/schemathesis/issues/4099)
- False positive `negative_data_rejection` when a `before_call` hook reassigns request parameters. [#4101](https://github.com/schemathesis/schemathesis/issues/4101)
- Pad negative-mode arrays to satisfy `minItems` so per-item violations fire instead of length violations.
- Send `formData` Swagger 2.0 parameters as form payloads when `consumes` only declares non-form media types.
- Generate positive body cases for schemas inheriting `additionalProperties: false` through deep `allOf` chains.
- Missing `sqlite-libs` in docker images.
- Emit non-empty XML element values for string fields so server-side keywords reach coverage.
- Cover each `discriminator` branch when the type tag literal differs from the schema name.

## [4.18.4](https://github.com/schemathesis/schemathesis/compare/v4.18.3...v4.18.4) - 2026-05-12

### :bug: Fixed

- Serialize nested-object query parameters using recursive bracket notation.
- Detect Tomcat strict-decoder rejection when the response carries the default HTML error page.
- Cover both branches of non-body `oneOf: [array, string]` parameters by forcing non-empty strings.
- Pin `Content-Type` to the body media type when it is declared as an explicit header parameter.
- Crash in coverage phase on schemas with property names `pattern`/`minLength`/`maxLength` (e.g. Kubernetes CRDs).
- Crash in fuzzing phase on negative mutations of bundled `$ref` schemas carrying sibling validation keywords.
- Generate a positive coverage case for `additionalProperties: {schema}` on objects without explicit `type: object`.
- Emit a populated positive baseline for `type: array` parameters so item-level keywords reach coverage.
- Drop wildcard `*/*` from Swagger 2.0 `consumes` so coverage requests carry a concrete `Content-Type`.
- Treat 409 Conflict as a valid rejection status for `negative_data_rejection`.
- Retry slow schema endpoints (read timeouts) under `--wait-for-schema`. [#4058](https://github.com/schemathesis/schemathesis/issues/4058)
- False positive `negative_data_rejection` on query-level `additionalProperties` mutations. [#3730](https://github.com/schemathesis/schemathesis/issues/3730)
- Resolve bundled `$ref` in `positive_data_acceptance` hint to avoid false "additional properties" suggestions.
- Generate positive body cases for schemas combining `allOf` with `readOnly` required properties.
- Emit a unique-array case alongside the duplicate for scalar parameters declaring `uniqueItems`.

## [4.18.3](https://github.com/schemathesis/schemathesis/compare/v4.18.2...v4.18.3) - 2026-05-12

### :bug: Fixed

- Crash in coverage phase on multipart bodies whose schemas reference each other.
- Crash in coverage phase on `application/x-www-form-urlencoded` bodies declared as top-level arrays or scalars.
- Substitute path templates whose placeholder names contain dots or other non-identifier characters.
- Crash in fuzzing phase when multi-target negative mutations cleared a shared `$ref` body before required-path propagation.
- Keep producer operations as stateful roots when their request body carries a self-referential `id` field.

## [4.18.2](https://github.com/schemathesis/schemathesis/compare/v4.18.1...v4.18.2) - 2026-05-11

### :rocket: Added

- Probe for strict URL decoders (Tomcat, common WAFs) and sanitize backslash/control chars from generated path strings when the server rejects them.

### :bug: Fixed

- Skip stateful root rules for operations whose inputs reference producer-supplied resource fields.
- Accept skewed length distributions across sibling quantifiers when rewriting `pattern` against `maxLength`.
- Drop spec `example`/`examples`/`default` values that cannot be validated against the schema in positive coverage.
- Honour per-operation `phases.stateful.enabled = false` in the state machine.
- Treat field-level body `must not be blank` feedback as a body-required signal so generation stops emitting empty bodies.
- Recognise `content` as a single-property response wrapper during dependency inference.
- Skip `use_after_free` false positives when the DELETE itself returned a non-2xx status (server crash or 404).
- Propagate error-feedback observations on first occurrence so coverage reacts to examples-phase 4xx evidence immediately.

### :racing_car: Performance

- Faster coverage-phase generation for formats the active JSON Schema draft does not validate.

## [4.18.1](https://github.com/schemathesis/schemathesis/compare/v4.18.0...v4.18.1) - 2026-05-10

### :wrench: Changed

- Seed strategy draws in `add_single_example` unconditionally so example generation is deterministic.
- Recognize `application/jwt`, `text/json`, `application/x-json` as JSON media types.
- Sort failures alphabetically by operation label for stable output ordering.

### :bug: Fixed

- Cover each discriminator-pinned `oneOf` branch when the branch is a `$ref` with sibling pin keywords.
- Honour `example`/`examples`/`default` on array items so curated values reach populated arrays instead of synthetic empty fills.
- Recover spec-declared `example`/`examples`/`default` values that carry readOnly-stripped properties by dropping those keys before validating.
- Cover numeric `oneOf`/`anyOf` branches when spec examples only match a sibling branch.
- Skip type-violation negatives for `multipart/form-data` string properties — stringification makes them wire-indistinguishable from enum violations.
- Honour `if`/`then`/`else` constraints in positive and negative coverage.
- Generate type-violation negatives for properties combining `type` and `enum` when canonicalization drops the explicit `type`.
- Drop sibling keys alongside `$ref` in OpenAPI 3.0 / Swagger 2.0 schemas.
- Respect `maxProperties` in positive coverage cases for `additionalProperties` schemas.
- Preserve `required` for `allOf` schemas combined with nullable `$ref`.
- Filter spec-provided examples and defaults when the schema uses Draft-4-only constructs.
- Drop positive coverage bodies that violate sibling `anyOf`/`oneOf` constraints.
- Emit empty-array `minItems` negatives for array schemas that also declare `examples`/`example`/`default`.
- Cover `maxLength`/`minLength` boundary strings for nullable string schemas (`type: ["string", "null"]`).
- Cover each `items` branch in positive coverage when the array has size constraints.
- Drop duplicate object bodies in positive coverage when scenarios collapse to the same value.
- Skip `multipart/form-data` property mutations whose stringified value still satisfies the schema.
- Cover falsy `default` and `example` spec hints (`0`, `""`, `false`, `[]`, `{}`) in positive coverage.
- Surface per-property `example`/`default` into recursively-generated object templates instead of synthesising values that ignore them.
- Cover the numeric branch of `type: ["string", "number", ...]` schemas in positive coverage.
- Cover positive parameter values (e.g. enum query params) when the body is unsatisfiable.
- Negative coverage for `propertyNames`: emit objects with keys violating the sub-schema constraints.

## [4.18.0](https://github.com/schemathesis/schemathesis/compare/v4.17.0...v4.18.0) - 2026-05-08

### :rocket: Added

#### Resource pool & captured IDs

- Capture identifiers from `{<id>: <object>, ...}` map-by-id GET responses (e.g. team / pod / cluster status maps).
- Capture every element of list-shaped responses into the pool, not just the first.
- Capture pool entries from custom wrappers, nested envelopes, and multi-array-root GET responses.
- Apply pool overlay to foreign-key fields nested inside request body objects.

#### Error feedback (4xx parsers)

- Refine generation from 4xx errors (Spring, Pydantic, DRF, Rails, Laravel, ASP.NET, Symfony, Zod, AJV, go-validator, Confluent, marshmallow, Flask-RESTful, Flask-RESTX, Litestar).

#### Adaptive operation handling

- Detect runtime auth requirements from 401/403 responses on operations the spec declares public.
- Skip operations that consistently return `405 Method Not Allowed` and surface a `method_not_allowed` warning.

#### GraphQL

- GraphQL fuzzing: dispatch producer mutations first and reuse captured identifiers across test cases.
- GraphQL stateful phase: chained operation scenarios.

#### Configuration

- `extra-data-sources` config for the examples and coverage phases. [#3972](https://github.com/schemathesis/schemathesis/issues/3972)
- Document the JSON Schema for `schemathesis.toml` for editor autocompletion. [#3971](https://github.com/schemathesis/schemathesis/issues/3971)

### :bug: Fixed

#### Coverage phase

- Skip `pattern` rewrites that collapse optional variable-length sub-groups to `{0}`.
- Skip `{}` as positive coverage body for schemas with `minProperties` but no `required` fields.
- Coverage positive cases from `oneOf`/`anyOf` branches violating a root-level constraint (e.g. `type: object` branch under `type: array` root) were yielded as valid.
- Positive-mode generation collapse for `readOnly` fields nested in `allOf` and listed in parent `required`.
- Honor `minimum: 0` / `maximum: 0` and Draft 4 boolean `exclusiveMinimum` / `exclusiveMaximum` in coverage-phase number generation.
- Positive-mode coverage skipped object schemas with annotations next to unsatisfiable optional properties.
- Skip parameter-mutation coverage cases when no positive body can be generated.
- Coverage near-boundary numbers drift from `multipleOf` due to IEEE-754 subtraction (e.g. `99999.99 - 0.01`).
- Coverage boundary numbers fail validation when both bounds are exclusive (e.g. `exclusiveMinimum: 0` + `exclusiveMaximum: 1`).
- Preserve `minLength` / `maxLength` when the `pattern` rewrite cannot encode them.
- Emit `format: uuid` negative cases in coverage on OpenAPI 3.0 / Swagger 2.0 schemas.
- Emit `minProperties` / `maxProperties` violations for object schemas alongside `additionalProperties`.

#### Resource pool & captured IDs

- Mismatched parent/child path parameters in pool draws for hierarchical operations.
- Recognize nested foreign-key body fields independently of the spec's `paths` ordering.
- Recognize body foreign-key fields nested behind `allOf` / `oneOf` / `anyOf` composition.
- Drop spec examples invalidated by inferred constraints from the example mixer.
- Pick up in-place mutations of bundled `$ref` targets when generating from cached schemas.
- Pool overlay corrupting nested object siblings during coverage generation.
- Stop re-feeding deleted resource identifiers to subsequent operations.
- False positive `positive_data_acceptance` when a runtime pool body variant was missing required fields. [#3949](https://github.com/schemathesis/schemathesis/issues/3949)

#### `use_after_free` check

- False positive `use_after_free` on a second DELETE - DELETE is idempotent (RFC 7231 §4.3.5).
- False positive `use_after_free` after a DELETE on a collection path with no path parameters.
- Include the prior DELETE in `use_after_free` reproduce when it is a sibling step.

#### Validation false positives

- False positive `negative_data_rejection` for integer/number query parameters when an array element is a numeric string. [#3931](https://github.com/schemathesis/schemathesis/issues/3931)
- False positive `negative_data_rejection` on 405 responses from routing-level rejection.
- False positive `negative_data_rejection` for body schemas combining `$ref` with sibling keywords.
- False positive `response_headers_conformance` for Swagger 2.0 array headers serialised via `collectionFormat`.

#### Reports & output

- JUnit and Allure reports marked all test cases as skipped when a schema had no inline examples, even though Coverage or Fuzzing phases ran successfully afterwards. [#3738](https://github.com/schemathesis/schemathesis/issues/3738)
- Preserve trailing test events when producer threads exit at a phase boundary.

#### Other

- Panic during response validation for schemas with very large `{0,N}` regex quantifiers (e.g. `{0,404600}`).
- `Runtime Error` from invalid Schema Object when every required parameter of a set is excluded from generation.
- Set `filename` on binary `multipart/form-data` parts; use `encoding.headers.Content-Disposition` if present, field name otherwise. [#3951](https://github.com/schemathesis/schemathesis/issues/3951)
- Reject `.` and `..` path-parameter values; URL normalisation routes the request to a different operation.

### :wrench: Changed

#### Resource & foreign-key recognition

- Recognize more path parameters as resource identifiers.
- Recognize camelCase foreign-key field names (`locationId`, `userUuid`, `orderId`).
- Recognize plural foreign-key array fields (`site_ids`, `userUuids`, `session_guids`).
- Treat `_name`-suffixed body fields as attributes when no path or schema backs the inferred resource (`first_name`, `last_name`).
- Rebind body and query self-FK slots to the path-derived parent when the parent has the same field.
- Prefer same-module variants for spec-suffixed duplicates (`Group` / `Group1`, `Member` / `Member1`).
- Steer path slots to the same-module resource the operation actually returns when the suffix matcher would pick a cross-module candidate.

#### Stateful & output

- Tolerate per-operation transport failures in the stateful phase; abort only when several operations fail.
- Group consecutive same-title failures (e.g. multiple schema violations on one response) under a single header with a violation count.

#### Generation

- Negative-mode fuzzing distributes mutations across all schema depths.

#### Schema & dependencies

- Remove direct dependency on `jsonschema`.
- Recognize `application/jose+jwe` as JSON media type.

### :racing_car: Performance

- Up to 2x faster schema processing on large specs (Stripe, VMware, OSIsoft) and ~40% faster CLI startup.
- ~75% lower peak memory for large scenarios when writing NDJSON reports.
- Cap shell-escaped values in reproduce-curl commands at 64 KB with an inline truncation marker.
- Avoid unnecessary function digest calculations when Hypothesis database is disabled.

## [4.17.0](https://github.com/schemathesis/schemathesis/compare/v4.16.1...v4.17.0) - 2026-04-30

### :rocket: Added

- Capture path-parameter values from successful 2xx requests for reuse during fuzzing.
- Capture request-body field values from successful 2xx requests for reuse during fuzzing.
- Coverage phase records request identifiers into the runtime resource pool for reuse in later phases.
- Use identifiers from the runtime resource pool for resource-bound parameters and body fields during the coverage phase.
- Use captured body-field values to fill resource-bound fields in the examples phase.
- Enable the runtime resource pool for producers that return empty response bodies.
- Chain `st fuzz` scenarios via inferred and schema Links, biased 80% toward link-driven steps.
- Pick correlated identifiers for nested-resource operations during the coverage phase.
- Dependency inference recognizes `<resource>Name`-style body fields on collection paths (e.g. `POST /products {productName: ...}`).
- Dependency inference recognizes more identifier-style path parameters (e.g. `username`, `containerGroupName`).
- Dependency inference treats `POST /resource/{name}` as a producer when the response has no body.
- Dependency inference treats `POST /collection {idField: ...}` as a producer when the response has no body.
- Dependency inference recognizes `GET /collection` returning an array of identifier strings.
- Dependency inference recognizes plural `{ids}` path parameters (e.g. `GET /persons/{ids}`).
- Seed the runtime resource pool with identifier values from a Bearer JWT or HTTP Basic username.

### :bug: Fixed

- False positive `negative_data_rejection` for body-level type mutations on `multipart/form-data` endpoints. [#3801](https://github.com/schemathesis/schemathesis/issues/3801)
- False positive `negative_data_rejection` for body fields with `format: binary` or `format: byte`.
- Crash on schemas with non-schema values inside `properties` (e.g. an integer where a sub-schema is expected).
- Cascading generation failures after one schema corrupted shared `hypothesis-jsonschema` constants in the same process.
- Crash on `$ref` with sibling keywords when exploring the Python API outside the pytest runner.
- `HypothesisRefResolutionError` when a `$ref` and its target both have distinct `anyOf` lists.
- Report malformed sub-schemas (e.g. `description: null`) as a clean schema error.
- `Unsatisfiable` for arrays with `allOf` of multiple `contains` requiring distinct `const` values.
- Operation scheduling respects RESTful method priority even when all operations collapse into one layer.
- Draft-03 schemas surface as a clean `InvalidSchema` instead of a generic `InvalidArgument` from the strategy generator.
- False `InfiniteRecursiveReference` on cycles breakable through `patternProperties`.
- False `InfiniteRecursiveReference` on cycles breakable through `oneOf`/`anyOf`, top-level `allOf`, or unused `definitions`.
- False positives from `\p{X}` Unicode property escapes inside character classes (e.g. `[\p{Alnum}_]+`).
- Translate POSIX character classes (e.g. `[[:alnum:]_]`) to Python equivalents instead of misparsing them.
- Silent character-set widening when `\p{X}` patterns combine with PCRE class-set operators (`||`, `&&`) or nested classes.
- Runtime Error in negative generation for OpenAPI 3.1 schemas with `prefixItems`. [#3842](https://github.com/schemathesis/schemathesis/issues/3842)
- Honor `discriminator` pin in `oneOf`/`anyOf` validation under Draft 4 (OpenAPI 2.0/3.0).
- Spurious `FlakyStrategyDefinition` from `st fuzz` when the time limit trips mid-scenario.
- Crash in the examples phase when a body example contained `format: binary` data alongside captured pool values.
- Resource-pool variants for path/query/header parameters skip values that violate the destination schema.
- Bodies missing required fields when a captured value is overlaid on a schema without `type: object`.
- Boolean path parameters rewritten to integer `1` when the path also contains an integer parameter.
- Examples violating their own schema surfacing as POSITIVE generation cases.
- Duplicate required header entries when a spec parameter and a security scheme share a header name.
- NDJSON reports truncated after the first event from a threaded `requests` import race in the writer.

### :wrench: Changed

- Include `meta` in NDJSON reports.
- Probe each path with undeclared HTTP methods once per path instead of once per declared operation.

## [4.16.1](https://github.com/schemathesis/schemathesis/compare/v4.16.0...v4.16.1) - 2026-04-26

### :bug: Fixed

- `auth` API on `LazySchema` to match `BaseSchema`. [#3797](https://github.com/schemathesis/schemathesis/issues/3797)

## [4.16.0](https://github.com/schemathesis/schemathesis/compare/v4.15.2...v4.16.0) - 2026-04-26

### :rocket: Added

- `schemathesis.openapi.require_security_scheme()` for scoping auth providers to specific OpenAPI security schemes. [#3745](https://github.com/schemathesis/schemathesis/issues/3745)

### :bug: Fixed

- Query parameters not serialized when `style`/`explode` are omitted from the spec, ignoring OpenAPI 3.0 defaults.
- Use the matching registered serializer for multipart fields with `encoding.contentType`. [#3785](https://github.com/schemathesis/schemathesis/issues/3785)
- `before_call` hook setting a missing required header in the coverage phase had no effect. [#3784](https://github.com/schemathesis/schemathesis/issues/3784)
- Request timeouts reported as a check failure when a replay made them flaky.

#### `positive_data_acceptance` false positives

- *`example` values violating constraints (examples phase):*
  - When an object schema-level `example` has a property violating a nested `format` constraint (e.g. `date-time` without timezone).
  - When a parameter-level `example` value violates its declared schema type.
  - When a schema-level parameter `example` violates the parameter's own constraints (e.g. `pattern`).
  - When a response-derived parameter example violates the parameter's schema constraints.
  - When a response-derived parameter example violates the parameter's `format` constraint.
  - When a property `example` violates its field's own type (also applies to the coverage phase).
  - For content-encoded header parameters with object examples.
  - For property examples violating `anyOf`/`oneOf` constraints via bundled `$ref`s.
  - For array body properties with `minItems` > 1 and object items.
  - When assembled body violates the schema (e.g. `allOf` with `additionalProperties: false`).
  - When a required property has an unsatisfiable schema.

- *Composition (`allOf` / `oneOf` / `anyOf` / `$ref`) in the coverage phase:*
  - For `oneOf` branches with nested multi-`$ref` `allOf`.
  - For `oneOf` body schemas where generated values satisfy multiple branches simultaneously.
  - For `oneOf` body schemas where a branch requires fields only defined in the parent schema.
  - When an `anyOf` branch has `const: null` but a sibling `type` constraint excludes `null`.
  - When a multi-level `allOf` chain causes required properties from a base schema to be generated as `null`.
  - For body schemas with `$ref` + `additionalProperties: false` and `pattern`/`minLength`/`maxLength` constraints.

- *`enum` vs sibling constraints (coverage phase):*
  - For required array properties with an unsatisfiable `enum` constraint.
  - For body properties where all `enum` values violate a sibling constraint (e.g. `maxLength`).
  - When an enum contains values violating the declared `type` (e.g. YAML-parsed `false` for `type: string`).
  - When `enum` contains values violating the declared `type` in template body generation.

- *Structural `required` / `properties` mismatches:*
  - When a nested required field is unsatisfiable, making the parent object invalid (coverage phase).
  - When `required` lists fields absent from `properties` (examples phase).
  - When a nested object schema has `required` properties absent from `properties` (coverage phase).
  - When a property has `type: object` alongside `items` (coverage phase).
  - When a property has a boolean `false` schema (coverage phase).
  - For `type: string` properties that also declare `properties: {}` (coverage phase).

- *Pattern / keyword combinations (coverage phase):*
  - For string parameters with `pattern` containing alternation inside a quantified group (e.g. `([a-z]|-[a-z])*`).
  - For string fields with `format: uuid` and optional-hyphen `pattern`.
  - When a schema has `pattern` alongside a non-string `type` (e.g. `number`).
  - When `propertyNames` restricts object keys and `additionalProperties` is present. [#3771](https://github.com/schemathesis/schemathesis/issues/3771)
  - For body properties with `format` constraints in negative mode.

#### `negative_data_rejection` false positives

- *`pattern` + length-constraint interaction:*
  - For string fields with `pattern` + `maxLength` where `maxLength` was silently lost into an unanchored regex quantifier.
  - For string fields where `pattern` has an inner quantifier (e.g. `^[a-z]([-a-z]*[a-z])?$`) and `maxLength` is present.
  - When a `pattern` optional group wraps variable-length content and `maxLength` is present (coverage phase).
  - When `pattern` with nested quantifiers caused `maxLength`/`minLength` to be silently dropped from the schema.
  - For `pattern` fields ending with `\x1c`–`\x1f` control characters (coverage phase).

- *Wire-identical type mutations:*
  - For `application/x-www-form-urlencoded` and `application/xml` body properties where type mutations are wire-identical (e.g. `integer` stringifies to a valid string).
  - For `application/x-www-form-urlencoded` body properties whose schema contains `$ref` to bundled definitions.
  - For `application/x-www-form-urlencoded` body properties with nested array/object mutations whose serialized form satisfies the schema.

- *Schema-shape edge cases (coverage phase):*
  - When `additionalProperties` is a schema object and `required` has exactly 2 fields.
  - When a schema has 15 or more `properties` and exactly 2 required fields.
  - For body objects with `additionalProperties: {}`.
  - For nullable string properties with `maxLength`, `minLength`, or `format` constraints.
  - When a string property has both `enum` and `maxLength`/`minLength`.
  - For body properties with `type: integer` and inapplicable `minLength`/`maxLength` constraints.
  - For `multipart/form-data` fields with `format: binary` and `nullable: true`. [#3777](https://github.com/schemathesis/schemathesis/issues/3777)
  - For `maxItems` array constraints with complex nested item schemas.

#### Runtime errors in `negative_data_rejection`

- When a query, header, or cookie parameter `pattern` produces a large DFA (e.g. `\S{1,8192}`).
- When a parameter schema has a `pattern` that jsonschema_rs rejects (e.g. `{,3}` as an incomplete quantifier).

#### Crashes

- Crash generating curl command when a negative coverage case has a primitive body (e.g. `integer` form-urlencoded schema).
- Crash in the coverage phase for `application/x-www-form-urlencoded` requests with `format: binary` body fields in negative mode.
- Crash in the examples phase when a property has an unsatisfiable schema (e.g. `not: {}`).
- Crash when a schema has boolean property keys (YAML artifact from bare `on:` fields) in the coverage phase.
- Crash in the coverage phase when a body with boolean property keys is serialized for deduplication in negative mode.

#### Schema-invalid generated bodies (coverage phase)

- Schema-invalid body when `required` names a property absent from `properties` in the coverage phase.
- Schema-invalid body when a Swagger 2.0 array parameter has `enum` at the array level with `items` also defined in the coverage phase.
- Schema-invalid positive body when a schema combines `allOf` (with required fields) and outer-level `properties` in the coverage phase.
- Schema-invalid positive body when a schema property's `default` or `example` fails `format` validation (e.g. `"7.00:00:00"` for `format: duration`) in the coverage phase.

## [4.15.2](https://github.com/schemathesis/schemathesis/compare/v4.15.1...v4.15.2) - 2026-04-14

### :wrench: Changed

- Show compact path for body property violations instead of a verbose chain.

### :bug: Fixed

- False positive `negative_data_rejection` for integer query parameters with type mutations. [#3712](https://github.com/schemathesis/schemathesis/issues/3712)
- False positive `positive_data_acceptance` for arrays with `uniqueItems` and enum items.

## [4.15.1](https://github.com/schemathesis/schemathesis/compare/v4.15.0...v4.15.1) - 2026-04-10

### :bug: Fixed

- False positive `negative_data_rejection` for `type: number` body fields in fuzzing. [#3697](https://github.com/schemathesis/schemathesis/issues/3697)
- False positive `negative_data_rejection` for `type: integer` query parameters mutated to array. [#3697](https://github.com/schemathesis/schemathesis/issues/3697)
- Double JSON encoding for `content: application/json` query parameters in coverage phase. [#3701](https://github.com/schemathesis/schemathesis/issues/3701)
- Sibling keywords on `$ref` properties ignored in examples phase for OAS 3.1 schemas. [#3698](https://github.com/schemathesis/schemathesis/issues/3698)
- False positive `positive_data_acceptance` for headers with RFC 9110 control characters. [#3696](https://github.com/schemathesis/schemathesis/issues/3696)
- False positive `positive_data_acceptance` for path parameters containing null bytes. [#3696](https://github.com/schemathesis/schemathesis/issues/3696)
- JUnit XML missing `unsupported_method` failures from coverage phase. [#3699](https://github.com/schemathesis/schemathesis/issues/3699)

## [4.15.0](https://github.com/schemathesis/schemathesis/compare/v4.14.3...v4.15.0) - 2026-04-05

### :rocket: Added

- `st fuzz` command for continuous multi-step API fuzzing across operation sequences.
- Structured generation for `If-Match`, `If-None-Match`, `If-Modified-Since`, `If-Unmodified-Since`, and `Range` headers.
- Apply `filter_case` and `map_case` hooks in the coverage phase. [#3675](https://github.com/schemathesis/schemathesis/discussions/3675)
- `schemathesis.pytest.parametrize()` for testing multiple named schemas in a single test function. [#1409](https://github.com/schemathesis/schemathesis/issues/1409)
- Validate `discriminator` property values against known schema mappings in `response_schema_conformance`. [#1589](https://github.com/schemathesis/schemathesis/issues/1589)
- Pin `discriminator` property to the correct value when generating data for `oneOf`/`anyOf` schemas. [#1589](https://github.com/schemathesis/schemathesis/issues/1589)

### :wrench: Changed

- Make `--wait-for-schema` retry on HTTP 503 responses. [#3672](https://github.com/schemathesis/schemathesis/issues/3672)
- Use native subtest status labels without redundant parameter suffixes in the `pytest` plugin.
- Allow reusing the same test function across multiple schemas via `schema.parametrize()`.
- Report all distinct JSON Schema errors per response in `response_schema_conformance` and `response_headers_conformance`. [#1174](https://github.com/schemathesis/schemathesis/issues/1174)

### :bug: Fixed

- Wrong length constraints for patterns with multi-character repeated groups.

## [4.14.3](https://github.com/schemathesis/schemathesis/compare/v4.14.2...v4.14.3) - 2026-03-31

### :bug: Fixed

- `deadline=None` lost when `@settings` applied after `@lazy_schema.parametrize()`.
- `format: uuid` now generates RFC 4122 compliant UUIDs. [#2909](https://github.com/schemathesis/schemathesis/issues/2909)

## [4.14.2](https://github.com/schemathesis/schemathesis/compare/v4.14.1...v4.14.2) - 2026-03-28

### :bug: Fixed

- `AttributeError` on `DoctestItem` when schemathesis plugin is loaded. [#3663](https://github.com/schemathesis/schemathesis/issues/3663)
- Make dynamic auth (`[auth.dynamic.openapi.<scheme>]`) work with WSGI & ASGI transports. [#3664](https://github.com/schemathesis/schemathesis/issues/3664)

## [4.14.1](https://github.com/schemathesis/schemathesis/compare/v4.14.0...v4.14.1) - 2026-03-27

### :bug: Fixed

- `ModuleNotFoundError` on `xdist` session end when the allure extra is not installed.

## [4.14.0](https://github.com/schemathesis/schemathesis/compare/v4.13.0...v4.14.0) - 2026-03-27

### :rocket: Added

- Allure report integration. [#2756](https://github.com/schemathesis/schemathesis/issues/2756)
- Support for recording VCR, HAR, and JUnit XML reports from the `pytest` plugin via `schema.config.reports`. [#701](https://github.com/schemathesis/schemathesis/issues/701)
- `after_validate` hook fires after all checks run on a response, carrying a list of `CheckResult` objects.
- Examples phase generates optional properties and one disjoint set per `oneOf`/`anyOf` branch. [#2371](https://github.com/schemathesis/schemathesis/issues/2371)

### :bug: Fixed

- `format: email` fields generating values rejected by `jsonschema_rs` response validation.
- `flatmap_*` hooks raising `RuntimeError` in negative testing mode. [#3652](https://github.com/schemathesis/schemathesis/issues/3652)
- `allow-extra-parameters = false` now also suppresses unexpected properties in request bodies.
- Stateful checks (e.g. `use_after_free`) not triggering when run via `schema.as_state_machine()`.
- `InvalidSchema` exceptions displayed an empty message in `pytest` output.

### :wrench: Changed

- Suppress `HypothesisWarning` when overriding built-in string formats via `schemathesis.openapi.format()`. [#3269](https://github.com/schemathesis/schemathesis/issues/3269)

## [4.13.0](https://github.com/schemathesis/schemathesis/compare/v4.12.2...v4.13.0) - 2026-03-22

### :rocket: Added

- `[auth.dynamic.openapi.<scheme>]` config block for token fetch authentication that allows for dynamic authentication without writing Python code. [#3620](https://github.com/schemathesis/schemathesis/issues/3620)
- Use captured response data in the examples phase. [#638](https://github.com/schemathesis/schemathesis/issues/638)
- `--request-retries` to retry requests on network failures with exponential back-off.

### :wrench: Changed

- Strip API version prefixes during dependency inference.
- Do not cross-link same-named resources from different API namespaces in during dependency inference.

### :bug: Fixed

- `apply_to` / `skip_for` filter sets not updated between hook registrations, causing hooks registered after the first to silently receive the wrong filter set.
- Base URL truncated with an ellipsis in the startup summary on narrow terminals (e.g. CI environments). [#3618](https://github.com/schemathesis/schemathesis/issues/3618)
- Generated strings from regex patterns violating `minLength`/`maxLength` constraints in the coverage phase when `update_quantifier` cannot encode length into the pattern.

## [4.12.2](https://github.com/schemathesis/schemathesis/compare/v4.12.1...v4.12.2) - 2026-03-19

### :bug: Fixed

- False positive `positive_data_acceptance` in the coverage phase for path parameters with `minLength` greater than 1.

## [4.12.1](https://github.com/schemathesis/schemathesis/compare/v4.12.0...v4.12.1) - 2026-03-14

### :bug: Fixed

- Malformed request body media types (e.g. `application.json` instead of `application/json`) now report a clean "Schema Error" with the location in the schema instead of a raw Python traceback. [#3615](https://github.com/schemathesis/schemathesis/issues/3615)

## [4.12.0](https://github.com/schemathesis/schemathesis/compare/v4.11.2...v4.12.0) - 2026-03-11

### :rocket: Added

- Docker images now ship with [TraceCov](https://docs.tracecov.sh) pre-installed and enabled by default, providing schema coverage reports out of the box.

### :bug: Fixed

- False negative `missing_required_header` during the coverage phase when negative mode was active - the base test case used an invalid body, preventing header validation from being reached.
- False positive `negative_data_rejection` for path parameters with `format: uuid` and a `pattern` constraint in the fuzzing phase captured valid resource IDs are used. [#3603](https://github.com/schemathesis/schemathesis/issues/3603)
- False positive `positive_data_acceptance` when `requestBody` contains list-style OAS3 Example Objects - the inner `value` was not extracted, sending `{"value": ...}` as the body.

## [4.11.2](https://github.com/schemathesis/schemathesis/compare/v4.11.1...v4.11.2) - 2026-03-06

### :rocket: Added

- `positive_data_acceptance` failures now include a hint when Hypothesis-generated extra properties are the likely cause of rejection, suggesting `additionalProperties: false`. [#3583](https://github.com/schemathesis/schemathesis/issues/3583)

### :bug: Fixed

- Server-Sent Events: Parse `retry` field as integer.
- `ensure_resource_availability` no longer fires a false positive when a successful DELETE on the same resource ID exists in a different root's subtree. [#3588](https://github.com/schemathesis/schemathesis/issues/3588)

## [4.11.1](https://github.com/schemathesis/schemathesis/compare/v4.11.0...v4.11.1) - 2026-03-05

### :rocket: Added

- Support filesystem paths for `SCHEMATHESIS_HOOKS`.

### :memo: Documentation

- "Triaging Failures" guide.
- "Docker" guide.

### :bug: Fixed

- Server-Sent Events: Ignore invalid `retry` field values.
- Server-Sent Events: Treat empty `event` fields as `message`.
- `[auth.openapi.*]` HTTP Basic authentication now correctly applied when using WSGI or ASGI apps in pytest mode. [#3575](https://github.com/schemathesis/schemathesis/issues/3575)
- Misconfigured `[auth.openapi.*]` scheme names (e.g. typos) now emit a `UserWarning` in pytest mode, matching the existing CLI behavior. [#3575](https://github.com/schemathesis/schemathesis/issues/3575)
- False positive `negative_data_rejection` for `application/xml` body string fields in the fuzzing phase due to type mutations producing wire-identical strings (e.g. `False` -> `"False"`). [#3525](https://github.com/schemathesis/schemathesis/issues/3525)
- Internal `ValueError` when validating a response containing lone Unicode surrogate characters (e.g. `\uDCF3`); now reported as a `JSON deserialization error` since lone surrogates are invalid JSON per RFC 8259.
- False positive `negative_data_rejection` for `format: hostname` in OpenAPI 3.0.x during the coverage phase. [#3567](https://github.com/schemathesis/schemathesis/issues/3567)
- `Schema at` path in failure messages showing internal bundled form (e.g. `/x-bundled/schema1/...`) instead of the original schema path (e.g. `/components/schemas/.../`).
- Missing positive test data for `format: duration` during the coverage phase.
- Path generation now keeps explicit user-provided slash values (custom string formats, examples, and overrides) while still rejecting implicit and negative slash mutations to prevent misrouting. [#3571](https://github.com/schemathesis/schemathesis/issues/3571)
- Warning count in the final summary line now reflects the number of distinct warning kinds shown, not just `missing_auth` operations.
- False positive `use_after_free` when the server reuses freed resource IDs and a re-created resource is accessed in the same scenario. [#3582](https://github.com/schemathesis/schemathesis/issues/3582)
- Correctly resolve `$ref` inside `oneOf`/`anyOf` sub-schemas during the coverage phase. [#3584](https://github.com/schemathesis/schemathesis/issues/3584)
- `pytest.from_fixture().exclude()` (and `.include()`) intermittently failing with "does not match any API operations" on repeated runs when no `[[operations]]` are configured in `schemathesis.toml`. [#3572](https://github.com/schemathesis/schemathesis/issues/3572)

### :wrench: Changed

- Set `SCHEMATHESIS_HOOKS` to `/app/hooks.py` in Docker images with a stub hooks file to simplify the UX.

## [4.11.0](https://github.com/schemathesis/schemathesis/compare/v4.10.2...v4.11.0) - 2026-03-03

### :rocket: Added

- OpenAPI 3.2 support for the `QUERY` HTTP method.
- OpenAPI 3.2 support for `in: querystring` parameters.
- OpenAPI 3.2 support for Server-Sent Events (`text/event-stream`) response validation. [#3064](https://github.com/schemathesis/schemathesis/issues/3064)

### :bug: Fixed

- Legacy Draft 4 exclusive bounds in OpenAPI 3.1 schemas (`exclusiveMinimum: true`) no longer silently ignored.
- Coverage-phase crash: `ValueError: Unsupported type: 'Binary'` when a `oneOf`/`anyOf` schema has a sub-schema with `format: binary` array items.
- False positive `negative_data_rejection` for `application/xml` bodies in coverage due to type mutations producing wire-identical bytes. [#3525](https://github.com/schemathesis/schemathesis/issues/3525)
- False positive `negative_data_rejection` in fuzzing for integer/number path parameters when string mutations serialize to URL-decoded numeric values (e.g., `%2B1` -> `+1`).
- Schema-invalid positive values in coverage for schemas with `anyOf`/`oneOf` and `required` constraints. [#3520](https://github.com/schemathesis/schemathesis/issues/3520)
- `missing_required_header` now accepts `400`, `401`, `403`, and `422` (in addition to `406`) for missing non-`Authorization` required headers. [#3521](https://github.com/schemathesis/schemathesis/issues/3521)
- Coverage path parameter values no longer silently replaced with `"value"` when a custom format (e.g., `ipv4-network`) generates strings containing `/`. [#3527](https://github.com/schemathesis/schemathesis/issues/3527)
- Path examples containing `/` now escaped in examples phase when some path parameters are generated from schema. [#3533](https://github.com/schemathesis/schemathesis/issues/3533)
- Unresolvable `$ref`s inside parameter `content` schemas now reported as schema errors at load time instead of crashing at generation time.
- `filter_body` and other `filter_*` hooks now filter values in negative mode.

### :rocket: Performance

- ~2x faster negative test generation for operations with complex schemas; reference resolution skipped for ref-free schemas and cached for repeated calls.
- Less serialization work during negative test generation.
- Faster serialization via `jsonschema_rs.canonical.json.to_string` instead of `json.dumps(sort_keys=True)`.
- `hypothesis-jsonschema` patched to use `jsonschema_rs.canonical.json.to_string` instead of a custom encoder.
- Cached `can_negate` results during negative test generation.
- `jsonschema-rs` upgraded to 0.44.0 with `validator_cls_for` for draft detection.
- Custom `deepclone` replaced with `jsonschema_rs.canonical.schema.clone`.
- Faster patched `hypothesis-jsonschema` merge path via cached repeated merges and identity-merge skips.
- No template generation in the negative-only coverage phase.
- Cached repeated schema-based value generation in the coverage phase.

### :wrench: Changed

- Avoid extra transitive dependencies from `jsonschema`.
- Remove `colorama` from dependencies.
- Support for `pyrate-limiter>=4.0`.
- Pytest 9 native subtests; `pytest-subtests` dependency removed. [#3522](https://github.com/schemathesis/schemathesis/issues/3522)

## [4.10.2](https://github.com/schemathesis/schemathesis/compare/v4.10.1...v4.10.2) - 2026-02-15

### :bug: Fixed

- Connection failures when using multiple workers on free-threaded Python due to shared `requests.Session` across threads. [#3507](https://github.com/schemathesis/schemathesis/issues/3507)

## [4.10.1](https://github.com/schemathesis/schemathesis/compare/v4.10.0...v4.10.1) - 2026-02-10

### :bug: Fixed

- False positive `negative_data_rejection` for integer/number path parameters in the coverage phase.

## [4.10.0](https://github.com/schemathesis/schemathesis/compare/v4.9.5...v4.10.0) - 2026-02-07

### :rocket: Added

- Negative testing support for GraphQL schemas. [#2355](https://github.com/schemathesis/schemathesis/issues/2355)

### :bug: Fixed

- Misleading "Schema Error: Cannot generate test data" when `filter_case` hook rejects all generated cases. Now reports "Hook Error" with actionable guidance.
- Incorrect HTTP method shown in failure headers during coverage phase. [#3322](https://github.com/schemathesis/schemathesis/issues/3322)
- False positive `negative_data_rejection` failures for `format: password` and other formats without validation semantics. [#3480](https://github.com/schemathesis/schemathesis/issues/3480)

### :wrench: Changed

- Use `jsonschema-rs` for data validation instead of `jsonschema`.
- Docker images now use free-threaded Python 3.14 with GIL disabled (`PYTHON_GIL=0`), providing up to 65% faster multi-worker execution.

## [4.9.5](https://github.com/schemathesis/schemathesis/compare/v4.9.4...v4.9.5) - 2026-01-29

### :bug: Fixed

- Examples phase crashing with `RecursionError` when multiple `allOf` items reference the same schema target.
- Coverage phase generating "missing Content-Type header" test with Content-Type header present due to automatic JSON body serialization.

## [4.9.4](https://github.com/schemathesis/schemathesis/compare/v4.9.3...v4.9.4) - 2026-01-22

### :rocket: Added

- Detect foreign key fields (e.g., `customer_id`, `order_ids`) in responses and request bodies to generate additional stateful links.

### :bug: Fixed

- `map_*`, `filter_*`, and `flatmap_*` hooks receiving `GeneratedValue` wrappers instead of raw `dict` values in negative generation mode. [#3471](https://github.com/schemathesis/schemathesis/issues/3471)

## [4.9.3](https://github.com/schemathesis/schemathesis/compare/v4.9.2...v4.9.3) - 2026-01-21

### :bug: Fixed

- Coverage phase hanging on endpoints with many optional parameters due to combinatorial explosion. [#3046](https://github.com/schemathesis/schemathesis/issues/3046)
- Coverage phase crashing with `TypeError` when schema contains non-string `pattern` values (e.g., `"pattern": 0.0`).

## [4.9.2](https://github.com/schemathesis/schemathesis/compare/v4.9.1...v4.9.2) - 2026-01-18

### :bug: Fixed

- Custom media type strategies registered via `schemathesis.openapi.media_type()` not being applied in the coverage phase when using `@schema.parametrize()`. [#3345](https://github.com/schemathesis/schemathesis/issues/3345)
- `positive_data_acceptance` failures caused by RFC-invalid control characters in generated headers. Positive mode now generates only valid ASCII headers. [#3462](https://github.com/schemathesis/schemathesis/issues/3462)

## [4.9.1](https://github.com/schemathesis/schemathesis/compare/v4.9.0...v4.9.1) - 2026-01-15

### :bug: Fixed

- Duplicate entries in `required` array causing "non-unique elements" schema validation errors. [#3460](https://github.com/schemathesis/schemathesis/issues/3460)

## [4.9.0](https://github.com/schemathesis/schemathesis/compare/v4.8.0...v4.9.0) - 2026-01-13

### :rocket: Added

- OpenAPI 3.2 support.
- Mix schema examples into fuzzing and stateful data generation.
- Syntax-level fuzzing for JSON bodies in negative mode.
- NDJSON report format (`--report=ndjson`) for exporting all engine events as newline-delimited JSON.
- Capture primitive identifiers from POST/PUT responses returning bare strings or integers.
- Normalize schema names by stripping common suffixes (`-Output`, `-Input`, `Out`, `In`, `DTO`).
- Discover sub-resources inside array `items` (e.g., `BackupFile` from `AllBackups.imports[]`).
- Recognize `_name` and `-name` parameter suffixes for resource inference (e.g., `file_name` -> `File`).
- Match parameters to resources with matching suffixes or prefixes when exact match not found (e.g., `file_name` -> `BackupFile.name`, `group_slug` -> `GroupSummary.slug`).

### :wrench: Changed

- Show all affected operations in CLI warnings instead of truncating to 3.
- Deprioritize successfully deleted resources in variant selection to reduce wasted requests on non-existent resources.
- Generate clean HTTP headers (ASCII without control characters) 95% of the time to reduce invalid request errors.

### :bug: Fixed

- CLI headers (`-H`) not being passed to schema loading requests. [#3440](https://github.com/schemathesis/schemathesis/issues/3440)
- PCRE Unicode property escapes (`\p{L}`, `\p{N}`) in response schemas causing crashes during dependency analysis.
- OpenAPI 3.1 response schemas with conflicting `anyOf` arrays (e.g., different `const` values) causing crashes during dependency analysis.
- Negative testing error descriptions displaying internal bundled refs like `#/x-bundled/schema1` instead of original refs like `#/components/schemas/Item`.
- Resource pool lookups failing due to naming mismatch between producer ($ref-based) and consumer (path-based) sides.
- "Path parameter 'X' is not defined" errors when using captured resource values for endpoints with parameters that have no resource requirements.

## [4.8.0](https://github.com/schemathesis/schemathesis/compare/v4.7.9...v4.8.0) - 2026-01-05

### :rocket: Added

- Automatic success rate targeting to guide test generation toward valid API inputs.
- Translate PCRE Unicode property escapes (`\p{L}`, `\p{N}`) to Python regex equivalents.
- Propagate shared path parameters in inferred links for nested resources.
- Fuzzing phase now uses valid resource relationships for nested paths.

### :wrench: Changed

- Deprioritize `null` and `boolean` type mutations for path parameters to improve test budget efficiency.
- Recency-weighted sampling of captured resource IDs to reduce repeated operations on the same resources.
- Bias path parameter integers toward positive values to reduce test budget spent on likely invalid IDs.
- Use `st.sampled_from` for captured variants instead of schema augmentation.
- Context-aware resource pool to preserve diversity across parent resources.
- Bias test generation toward captured IDs over random values.
- Reduce negative test generation for parameters with captured response values.

### :bug: Fixed

- Captured resource ID selection biased toward early indices.
- Resource pool capacity too small, causing most captured resources to be evicted before use.
- Resource pool not recording IDs from successful responses when other test cases in the same scenario failed.
- Incorrect operation ordering within dependency layers.

## [4.7.9](https://github.com/schemathesis/schemathesis/compare/v4.7.8...v4.7.9) - 2025-12-30

### :rocket: Added

- Pre-populate resource pool with values from response examples.

### :bug: Fixed

- Unhandled `PermissionError` when loading config file.

## [4.7.8](https://github.com/schemathesis/schemathesis/compare/v4.7.7...v4.7.8) - 2025-12-28

### :wrench: Changed

- Improve dependency inference.

### :bug: Fixed

- Resources not captured when server returns different 2xx status code than documented.

## [4.7.7](https://github.com/schemathesis/schemathesis/compare/v4.7.6...v4.7.7) - 2025-12-22

### :memo: Documentation

- Fix code snippets config.

## [4.7.6](https://github.com/schemathesis/schemathesis/compare/v4.7.5...v4.7.6) - 2025-12-17

### :wrench: Changed

- Hook runtime errors are now reported as "Hook Error" instead of misleading "Schema Error".

## [4.7.5](https://github.com/schemathesis/schemathesis/compare/v4.7.4...v4.7.5) - 2025-12-10

### :bug: Fixed

- Crash when parameter has non-string `in` value.
- Crash during examples phase when schema contains non-string `pattern` value.
- Examples phase generating invalid data for schemas with `anyOf`/`oneOf` containing only `required` constraints. [#3404](https://github.com/schemathesis/schemathesis/issues/3404)
- Fuzzing phase failing with `unhashable type: 'GeneratedValue'` for `multipart/form-data` with custom encoding.

## [4.7.4](https://github.com/schemathesis/schemathesis/compare/v4.7.3...v4.7.4) - 2025-12-10

### :bug: Fixed

- `Binary` class causing JSON serialization errors in Hypofuzz due to `dataclasses.asdict()` exposing raw bytes.

## [4.7.3](https://github.com/schemathesis/schemathesis/compare/v4.7.2...v4.7.3) - 2025-12-08

### :wrench: Changed

- Add `409` to `positive_data_acceptance` check's default expected statuses to handle conflict responses (e.g., duplicate entries).

### :bug: Fixed

- Response schema validation errors displaying internal bundled refs like `#/x-bundled/schema1` instead of original refs like `#/components/schemas/Item`.

## [4.7.2](https://github.com/schemathesis/schemathesis/compare/v4.7.1...v4.7.2) - 2025-12-08

### :bug: Fixed

- Hypothesis `database` setting from `@settings` decorator or loaded profiles being ignored with `@schema.parametrize()`.
- `AttributeError` when using Schemathesis with HypoFuzz due to uninitialized `_override` attribute in `ProjectsConfig`.

### :wrench: Changed

- Bump `pytest-subtest` from <0.15.0 to <0.16.0.

## [4.7.1](https://github.com/schemathesis/schemathesis/compare/v4.7.0...v4.7.1) - 2025-12-07

### :bug: Fixed

- Stateful testing crash on links with nested `$ref`s. [#3394](https://github.com/schemathesis/schemathesis/issues/3394)

## [4.7.0](https://github.com/schemathesis/schemathesis/compare/v4.6.8...v4.7.0) - 2025-12-06

### :rocket: Added

- Coverage phase now generates test cases for `additionalProperties` with schema constraints.
- Coverage phase now generates test cases for `maxProperties` and `minProperties` constraints.
- Coverage phase now generates negative test cases for `prefixItems`.

### :bug: Fixed

- Coverage phase crash when `anyOf`/`oneOf` contains array schemas with tuple validation (`items` as list).
- Missing type violations in coverage phase for properties with `format: binary` in JSON request bodies.
- Missing curl reproduction commands for network errors with Hypothesis 6.148.7+.
- Missing type violations in coverage phase for properties with both `const` and `type` keywords.
- `PointerToNowhere` error when `prefixItems` contains `$ref` in Open API 3.1 schemas.
- `auth` argument passed to `call_and_validate` not being recognized by the `ignored_auth` check. [#3386](https://github.com/schemathesis/schemathesis/issues/3386)

## [4.6.8](https://github.com/schemathesis/schemathesis/compare/v4.6.7...v4.6.8) - 2025-12-04

### :bug: Fixed

- False positive in `negative_data_rejection` check when numeric strings are generated for integer/number path parameters.

## [4.6.7](https://github.com/schemathesis/schemathesis/compare/v4.6.6...v4.6.7) - 2025-12-04

### :wrench: Changed

- Use Python 3.14 in Docker images.
- Unsupported regex patterns are now removed with a warning instead of causing schema errors.

## [4.6.6](https://github.com/schemathesis/schemathesis/compare/v4.6.5...v4.6.6) - 2025-12-03

### :bug: Fixed

- False positive in `negative_data_rejection` check when multiple mutations conflict. [#3367](https://github.com/schemathesis/schemathesis/issues/3367)
- Path parameters containing `/` in their string representation routing requests to wrong endpoints during negative testing.

## [4.6.5](https://github.com/schemathesis/schemathesis/compare/v4.6.4...v4.6.5) - 2025-12-03

### :bug: Fixed

- False positive in `negative_data_rejection` check when single-element arrays serialize to scalar values for query/header/cookie parameters. [#3375](https://github.com/schemathesis/schemathesis/pull/3375)
- Support `$ref` inside link definitions in Open API 3.1. [#3377](https://github.com/schemathesis/schemathesis/pull/3377)

## [4.6.4](https://github.com/schemathesis/schemathesis/compare/v4.6.3...v4.6.4) - 2025-11-28

### :bug: Fixed

- Crash when handling connection errors with empty header values.
- Fuzzing phase not generating format-violating values for custom string formats.
- Fuzzing phase generating non-bytes values for custom binary media types like `application/x-tar`.

## [4.6.3](https://github.com/schemathesis/schemathesis/compare/v4.6.2...v4.6.3) - 2025-11-26

### :bug: Fixed

- Incomplete fix for false positive `API rejected schema-compliant request` for `application/x-www-form-urlencoded` with required body. [#3360](https://github.com/schemathesis/schemathesis/issues/3360)
- Fuzzing phase not generating format-violating values for `format` constraints like `uuid`.

## [4.6.2](https://github.com/schemathesis/schemathesis/compare/v4.6.1...v4.6.2) - 2025-11-25

### :bug: Fixed

- Nested external `$ref` links in multi-file schemas not resolving relative to their containing file. [#3361](https://github.com/schemathesis/schemathesis/issues/3361)
- False positive `API rejected schema-compliant request` for `application/x-www-form-urlencoded` with required body but no required properties. [#3360](https://github.com/schemathesis/schemathesis/issues/3360)

## [4.6.1](https://github.com/schemathesis/schemathesis/compare/v4.6.0...v4.6.1) - 2025-11-23

### :bug: Fixed

- False positive in `negative_data_rejection` check for `text/plain` and `application/octet-stream` endpoints where non-string values become valid after serialization.
- Authentication headers are no longer re-applied during negative testing when intentionally removed. [#3355](https://github.com/schemathesis/schemathesis/issues/3355)

## [4.6.0](https://github.com/schemathesis/schemathesis/compare/v4.5.4...v4.6.0) - 2025-11-22

### :rocket: Added

- **CLI**: Dependency-based operation ordering in non-stateful tests.
- **CLI**: Capture and reuse of successful API responses in the fuzzing phase.

### :racing_car: Performance

- Response deserialization caching for YAML and custom formats.

### :bug: Fixed

- **pytest**: Reproduction code is no longer shown for configuration errors like missing `base_url`.
- **pytest**: Seed from schema config is now properly applied to tests.
- **pytest**: Proxy from schema config is now properly applied to tests.
- **pytest**: Fuzzing phase-specific generation config (e.g., `max_examples`) is now properly applied to tests.
- `schemathesis.openapi.from_url()` now uses `wait_for_schema` from config when not explicitly provided.
- Stateful testing now supports custom deserializers for non-JSON response formats.
- Crash in coverage phase when encountering `items: false` with `prefixItems` in OpenAPI 3.1.0 schemas.
- Custom media type strategies now apply when `encoding.contentType` is an array. [#3339](https://github.com/schemathesis/schemathesis/issues/3339)
- False positives for `format: binary` and `format: byte` in negative testing.
- False positives for `application/x-www-form-urlencoded` bodies in negative testing. [#3338](https://github.com/schemathesis/schemathesis/issues/3338)
- Internal error during negative testing of `application/x-www-form-urlencoded` with WSGI apps.
- Infinite recursion during the examples phase if `allOf` contained `$ref` that required bundling.

## [4.5.4](https://github.com/schemathesis/schemathesis/compare/v4.5.3...v4.5.4) - 2025-11-18

### :bug: Fixed

- Invalid examples extracted from schemas with `allOf` and required fields. [#3333](https://github.com/schemathesis/schemathesis/issues/3333)

## [4.5.3](https://github.com/schemathesis/schemathesis/compare/v4.5.2...v4.5.3) - 2025-11-17

### :bug: Fixed

- Positive test cases generated without required body. [#3327](https://github.com/schemathesis/schemathesis/issues/3327)
- Incorrect error message when combining `@schema.given()` with schema examples. [#3328](https://github.com/schemathesis/schemathesis/issues/3328)

## [4.5.2](https://github.com/schemathesis/schemathesis/compare/v4.5.1...v4.5.2) - 2025-11-15

### :bug: Fixed

- `schema.given` now works with fixture-backed schemas regardless of decorator order. [#3320](https://github.com/schemathesis/schemathesis/discussions/3320)
- Internal error during OpenAPI operation lookup caused by vendor-specific string entries under `paths`.

## [4.5.1](https://github.com/schemathesis/schemathesis/compare/v4.5.0...v4.5.1) - 2025-11-12

### :bug: Fixed

- Fix propagation of `base_url` / session data from `Case.call_and_validate`, so auth checks no longer crash when schemas are loaded from files. [#3318](https://github.com/schemathesis/schemathesis/issues/3318)

## [4.5.0](https://github.com/schemathesis/schemathesis/compare/v4.4.4...v4.5.0) - 2025-11-12

### :rocket: Added

- Support for `pytest>=9.0`. [#3312](https://github.com/schemathesis/schemathesis/issues/3312) 
- OpenAPI-aware authentication via `[auth.openapi.<scheme>]` config. Automatically aligns with schema security definitions and warns about unused/misnamed schemes. [#1710](https://github.com/schemathesis/schemathesis/issues/1710)
- Display configuration file path in CLI output.

### :racing_car: Performance

- ~20% faster VCR cassette recording through output sanitization caching.
- ~10% faster CLI due to caching of config lookups.

### :bug: Fixed

- Comma-separated Content-Type strings used literally in multipart requests instead of selecting one type (e.g., `contentType: "image/png, image/jpeg"`).
- Missing Content-Type headers in multipart form data when encoding `contentType` is specified in OpenAPI schema.
- False negatives in negative testing mode when custom media type strategies are used with binary format request bodies.

### :fire: Removed

- Python 3.9 support.

## [4.4.4](https://github.com/schemathesis/schemathesis/compare/v4.4.3...v4.4.4) - 2025-11-08

### :racing_car: Performance

- 10-50% faster schema iteration through parameter bundling cache.

### :wrench: Changed

- Replace archived `backoff` with `tenacity`. [#3286](https://github.com/schemathesis/schemathesis/issues/3286)
- Suppress Hypothesis reproduction blocks in Schemathesis pytest failures.
- Improved `missing_required_header` check message to show which header was missing instead of repeating the check title.

### :memo: Documentation

- Improved checks reference documentation.

## [4.4.3](https://github.com/schemathesis/schemathesis/compare/v4.4.2...v4.4.3) - 2025-11-07

### :bug: Fixed

- Empty `$ref` references in schemas are now gracefully skipped during bundling.
- Custom format strategies returning binary data. [#3289](https://github.com/schemathesis/schemathesis/issues/3289)
- Duplicate exception reporting in pytest output.

## [4.4.2](https://github.com/schemathesis/schemathesis/compare/v4.4.1...v4.4.2) - 2025-11-07

### :rocket: Added

- `schema.find_operation_by_path(method, path)` to match actual request paths to API operations.

### :bug: Fixed

- Respect multiple OpenAPI 3.x response content types by matching schemas to the actual `Content-Type` header instead of always validating against the first declared media type.
- Handle OpenAPI 3.1 schemas that omit `paths` (e.g., webhook-only specs) by making path lookups resilient when `paths` is absent.
- Response schema validation not working for schemas with nested `$ref` chains in response definitions.
- Internal error when extracting examples from schemas with nested `allOf` structures.

### :racing_car: Performance

- ~5-30% performance improvements for iterating over API operations through base URL caching.
- 10-100x faster link generation for stateful testing on large APIs.

## [4.4.1](https://github.com/schemathesis/schemathesis/compare/v4.4.0...v4.4.1) - 2025-11-06

### :bug: Fixed

- Extracting incomplete schema-level and property-level examples when parent schema with `allOf` has its own complete example. [#3268](https://github.com/schemathesis/schemathesis/issues/3268)
- Coverage phase generating different negative cases for `not` schemas in `--mode=all` vs `--mode=negative`.

### :racing_car: Performance

- Faster CLI startup by lazy-loading Hypothesis only when running tests, not during help display or schema validation.

### :wrench: Changed

- Colorized the help output for `schemathesis` and `schemathesis run` to improve readability in terminals.

## [4.4.0](https://github.com/schemathesis/schemathesis/compare/v4.3.18...v4.4.0) - 2025-11-05

### :rocket: Added

- Support for custom content types in `multipart/form-data` encoding via OpenAPI's `encoding` property. [#697](https://github.com/schemathesis/schemathesis/issues/697)
- Option to make warnings cause test failures via `fail-on` in warnings configuration. [#2956](https://github.com/schemathesis/schemathesis/issues/2956)
- The `generation.allow-extra-parameters` config option to control whether Schemathesis generates unexpected query, header, or cookie parameters in negative testing (set to `false` to skip them entirely).
- Response deserializer hook for non-JSON schema conformance checks (`schemathesis.deserializer`). [#2934](https://github.com/schemathesis/schemathesis/issues/2934)
- Automatic dependency inference in Python stateful tests via `schema.as_state_machine()`.
- `schemathesis.serializer.alias()` to reuse built-in serializers (YAML, JSON, XML) for custom media types without reimplementing them. [#2952](https://github.com/schemathesis/schemathesis/issues/2952)
- Warning when API responses have structured schemas but no registered deserializer, helping catch silently skipped validation.

### :bug: Fixed

- Curl commands with non-printable characters now use shell-aware escaping and display warnings for unknown shells. [#2159](https://github.com/schemathesis/schemathesis/issues/2159)
- Internal error when the coverage phase generates data not serializable into media type registered via `schemathesis.openapi.media_type`.
- Internal error when negative testing encounters schemas with bundled references.
- Internal error when processing link definitions missing both `operationRef` and `operationId`.
- CLI now starts displaying the current operation as soon as execution begins, preventing the blank progress window most noticeable during the coverage phase.

### :wrench: Changed

- Custom media type strategies now support wildcard patterns (e.g., `image/*`) for all request body types, not just multipart encoding.
- Improved the missing-links error message to point directly to the stateful testing guide.
- Dependency inference now extracts fields from nested wrapper objects (`result`, `data`, `response`, `payload`).

### :memo: Documentation

- Expanded the stateful testing guide with detailed link examples, troubleshooting tips, and CLI behaviour notes.

## [4.3.18](https://github.com/schemathesis/schemathesis/compare/v4.3.17...v4.3.18) - 2025-11-02

### :bug: Fixed

- False positives in `negative_data_rejection` check when test cases are modified after generation by hooks, stateful testing, or auth providers. [#3073](https://github.com/schemathesis/schemathesis/issues/3073)
- Ignored per-operation exclusion via a config file when using `schemathesis.pytest.from_fixture`.

### :wrench: Changed

- Show mutation metadata in `negative_data_rejection` check for all testing phases.

## [4.3.17](https://github.com/schemathesis/schemathesis/compare/v4.3.16...v4.3.17) - 2025-11-02

### :rocket: Added

- Python 3.14 builds.

### :bug: Fixed

- Config-based auth, headers, test phases and generation settings not applied when using `schemathesis.pytest.from_fixture`.
- Support for method-based tests with `schemathesis.pytest.from_fixture`.
- Checks not loaded when using `schemathesis.pytest.from_fixture`, causing `AttributeError` when accessing `schemathesis.checks.*`.

### :wrench: Changed

- Improve error messages for exceptions in custom auth providers.
- Refactor coverage phase metadata to use type-safe enums instead of string-based checks.

### :racing_car: Performance

- ~30% faster fuzzing & stateful phases due to aggressive caching of data generation strategies.

## [4.3.16](https://github.com/schemathesis/schemathesis/compare/v4.3.15...v4.3.16) - 2025-10-30

### :wrench: Changed

- Improve error message when remote reference is not JSON / YAML.

### :racing_car: Performance

- ~10x faster data generation for schemas with `readOnly` / `writeOnly`.

## [4.3.15](https://github.com/schemathesis/schemathesis/compare/v4.3.14...v4.3.15) - 2025-10-29

### :bug: Fixed

- Override order for explicit transport arguments to `Case.call` and `Case.call_and_validate`.
- Generating `required` properties when they are absent from `properties` and `additionalProperties` is set to `false`.

### :wrench: Changed

- Health check failure errors now show the specific parameter and its schema causing slow generation or filtering issues.
- Allow accessing all registered check functions via `schemathesis.checks` by using a module-level `__getattr__`.
- Improve error messages for the `unsupported_method` check.

## [4.3.14](https://github.com/schemathesis/schemathesis/compare/v4.3.13...v4.3.14) - 2025-10-28

### :wrench: Changed

- Load `graphql` package lazily.
- `Unsatisfiable` schema errors now show the specific parameter and its schema.

## [4.3.13](https://github.com/schemathesis/schemathesis/compare/v4.3.12...v4.3.13) - 2025-10-26

### :bug: Fixed

- Allow `POST` API operations without request bodies to be used in stateful tests when provided via explicit Open API links. [#3087](https://github.com/schemathesis/schemathesis/discussions/3087)
- Link coverage reporting incorrectly marking parameterless links as "not applied".

### :wrench: Changed

- Add specification links to error messages on invalid schemas.
- Improve dependency inference.

## [4.3.12](https://github.com/schemathesis/schemathesis/compare/v4.3.11...v4.3.12) - 2025-10-25

### :wrench: Changed

- Infer links based on common REST patterns.
- Remove orphaned resources during dependency analysis.
- Allow randomly skipping non-body links to test invalid scenarios.
- Use `query`, `header` & `cookie` in dependency inference.
- Increased exploration rate for optional parameters in stateful testing.

## [4.3.11](https://github.com/schemathesis/schemathesis/compare/v4.3.10...v4.3.11) - 2025-10-24

### :bug: Fixed

- Do not conservatively consider all recursive references as infinite ones in the examples phase.
- Mishandled a case of infinite recursion in the example phase.
- Improve API spec detection for malformed JSON inputs.
- Internal error on empty `allOf` in the examples phase.

### :wrench: Changed

- Make `tomli` optional for Python 3.11+. [#3199](https://github.com/schemathesis/schemathesis/issues/3199)

## [4.3.10](https://github.com/schemathesis/schemathesis/compare/v4.3.9...v4.3.10) - 2025-10-22

### :bug: Fixed

- Internal error when generating invalid type in the coverage phase.
- Internal error when generating valid instance against an array of types in the coverage phase. [#3194](https://github.com/schemathesis/schemathesis/issues/3194)
- Missing required request body for schemas without validation keywords.

### :wrench: Changed

- Improve resources inference.

## [4.3.9](https://github.com/schemathesis/schemathesis/compare/v4.3.8...v4.3.9) - 2025-10-21

### :bug: Fixed

- Missing required request body for some schemas during the coverage phase.
- Adjust some schemas so `hypothesis-jsonschema` can generate data for them.

## [4.3.8](https://github.com/schemathesis/schemathesis/compare/v4.3.7...v4.3.8) - 2025-10-21

### :wrench: Changed

- Display mutation metadata in `negative_data_rejection` failures if available. Currently, only available for the coverage phase.
- Support `items` inside `requestBody` during dependency inference.

## [4.3.7](https://github.com/schemathesis/schemathesis/compare/v4.3.6...v4.3.7) - 2025-10-20

### :bug: Fixed

- Properly fix an empty list to `phases.coverage.unexpected-methods` disabling testing of unexpected HTTP methods.
- Import all checks inside `Case.validate_response`. It is relevant for manually constructing `Case` instances outside of Schemathesis tests. [#3184](https://github.com/schemathesis/schemathesis/discussions/3184)

### :wrench: Changed

- Infer subresource dependencies in responses.
- Avoid creating resources that are not objects.

## [4.3.6](https://github.com/schemathesis/schemathesis/compare/v4.3.5...v4.3.6) - 2025-10-20

### :wrench: Changed

- Support inference of dependencies from listings to subresources (`GET /orders` -> `GET /orders/{id}/notes`).

## [4.3.5](https://github.com/schemathesis/schemathesis/compare/v4.3.4...v4.3.5) - 2025-10-19

### :bug: Fixed

- Setting an empty list to `phases.coverage.unexpected-methods` will disable testing of unexpected HTTP methods.
- Schema bundler to correctly detect unbreakable indirect recursive cycles instead of failing with `RecursionError`.

### :wrench: Changed

- Display extraction failures for `requestBody` in explicit links.
- If `requestBody` is optional, choose empty body only in 5% of cases (instead of 50%).
- Add matching required fields from known resources during dependency analysis.
- Improve deduplication of inferred links.

## [4.3.4](https://github.com/schemathesis/schemathesis/compare/v4.3.3...v4.3.4) - 2025-10-17

### :wrench: Changed

- Deduplicate explicit and inferred links.
- Do not report extraction failures for inferred links.

## [4.3.3](https://github.com/schemathesis/schemathesis/compare/v4.3.2...v4.3.3) - 2025-10-15

### :rocket: Added

- Use `requestBody` to infer producer -> producer dependencies.

### :bug: Fixed

- Do not mark stateful transitions as covered if they were not actually applied.
- Avoid some false positives `negative_data_rejection` failures in stateful tests.

### :wrench: Changed

- Skip body transitions in small number of cases to allow discovering bugs triggered by non-stateful data in stateful tests.

## [4.3.2](https://github.com/schemathesis/schemathesis/compare/v4.3.1...v4.3.2) - 2025-10-14

### :bug: Fixed

- Incorrect reference resolution scope change when resolving responses. [#1184](https://github.com/schemathesis/schemathesis/issues/1184)

### :wrench: Changed

- Display cycles in error messages for infinitely recursive schemas.

## [4.3.1](https://github.com/schemathesis/schemathesis/compare/v4.3.0...v4.3.1) - 2025-10-14

### :bug: Fixed

- Path parameters with unsupported regex patterns now use sample values instead of failing generation during the coverage phase.

### :wrench: Changed

- Response schema validation errors now display the failing keyword first to prevent truncation.
- Support more scenarios for dependency inference.

### :racing_car: Performance

- Up to 2x performance improvement for dependency inference.

## [4.3.0](https://github.com/schemathesis/schemathesis/compare/v4.2.2...v4.3.0) - 2025-10-13

### :rocket: Added

- **Automatic API Operation Dependency Detection**: Schemathesis now automatically discovers dependencies between operations (e.g., `POST /users` -> `GET /users/{userId}`), enabling stateful testing without manual configuration. Currently detects path parameter dependencies; `query` / `body` parameter support coming in next release.

### :bug: Fixed

- Schema bundling on some recursive references leading to resolution error during testing.

## [4.2.2](https://github.com/schemathesis/schemathesis/compare/v4.2.1...v4.2.2) - 2025-10-11

### :bug: Fixed

- False positive error about recursive references when there are non-recursive and non-removable ones are present in the same schema.
- False positive error about recursive references in the examples phase.

### :wrench: Changed

- Improve recursive reference sanitization.

## [4.2.1](https://github.com/schemathesis/schemathesis/compare/v4.2.0...v4.2.1) - 2025-10-09

### :bug: Fixed

- False positive schema error message due to incorrect schema type detection. [#3149](https://github.com/schemathesis/schemathesis/issues/3149)

### :racing_car: Performance

- Up to ~20% faster VCR cassettes recording.
- Up to 2x performance improvement for the coverage phase.
- Up to ~25% performance improvement for the fuzzing phase.

## [4.2.0](https://github.com/schemathesis/schemathesis/compare/v4.1.4...v4.2.0) - 2025-10-03

### :bug: Fixed

- Properly generate boundary values for negative `maximum` during the coverage phase.
- **CLI**: Internal error if referenced API operation is unresolvable.
- **CLI**: Gracefully handle NULL byte in report path.
- Use default Hypothesis profile in to detect changed settings for stateful testing instead of the current one.
- Prevent missing required header check for optional authorization in OpenAPI.
- Properly close HAR files.
- Avoid excessive memory consumption in resolved schemas. [#1697](https://github.com/schemathesis/schemathesis/issues/1697)
- Properly search for `examples` in Open API 2.0 responses.
- Coverage phase missing some examples for request bodies.
- Accept booleans for parameter schemas in Open API 3.1.
- False positives in `negative_data_rejection` check for array of strings query parameters. [#3056](https://github.com/schemathesis/schemathesis/issues/3056)
- False positives in `negative_data_rejection` check for `application/x-www-form-urlencoded` media type.
- False positive report about missing path parameter during the coverage phase with `--mode=negative`.

### :wrench: Changed

- Improve error reporting on incorrect `type` values.
- **pytest**: Schemas with infinitely recursive references are reported as failures. [#947](https://github.com/schemathesis/schemathesis/issues/947)

### :racing_car: Performance

- Avoid choosing mutations that aren't applicable in the current context.
- Response schema validation is now 5–15x faster on average.
- Response header schema validation is now 15–30x faster on average.
- Speedup config hierarchy loading.

## [4.1.4](https://github.com/schemathesis/schemathesis/compare/v4.1.3...v4.1.4) - 2025-09-01

### :bug: Fixed

- Generating empty path parameters during the coverage phase leading to false negative response schema conformance failures.

## [4.1.3](https://github.com/schemathesis/schemathesis/compare/v4.1.2...v4.1.3) - 2025-08-28

### :bug: Fixed

- Incorrectly generated cURL command for empty headers.

## [4.1.2](https://github.com/schemathesis/schemathesis/compare/v4.1.1...v4.1.2) - 2025-08-25

### :bug: Fixed

- False positives in `ignored_auth` check if auth is declared as optional. [#3052](https://github.com/schemathesis/schemathesis/issues/3052)

## [4.1.1](https://github.com/schemathesis/schemathesis/compare/v4.1.0...v4.1.1) - 2025-08-23

### :bug: Fixed

- False positives in `use_after_free` check when validation errors occur before resource existence checks.
- Ignored `apply_to` and `skip_for` filters in `map_case`, `filter_case`, `flatmap_case`, and `before_generate_case` hooks.
- Resetting hook filters in case of suppressed errors during hook registration.

### :wrench: Changed

- Display all cURL commands for stateful failures.
- Inject unconstrained path parameters when missing in the operation definition (schema error still reported).

## [4.1.0](https://github.com/schemathesis/schemathesis/compare/v4.0.26...v4.1.0) - 2025-08-17

### :rocket: Added

- **Automatic Link Inference**: Schemathesis now automatically generates OpenAPI links by analyzing `Location` headers from API responses. [#2953](https://github.com/schemathesis/schemathesis/issues/2953)
- `--max-redirects` CLI & config file option. [#712](https://github.com/schemathesis/schemathesis/issues/712)
- `enabled` config file option to disable all test phases. [#2951](https://github.com/schemathesis/schemathesis/issues/2951)
- Support PyPy3 on best effort basis without running tests in CI due to long running time. [#1079](https://github.com/schemathesis/schemathesis/issues/1079)

### :bug: Fixed

- Ignored `codec` for header generation.
- Properly try to load schema as YAML if the `Content-Type` header is unknown.

### :wrench: Changed

- `before_call` hooks now accept `kwargs` as a regular parameter instead of `**kwargs`. There is a backward compatibility shim for existing hooks with `**kwargs` signatures. The old calling convention will be removed in Schemathesis 5.0. [#3028](https://github.com/schemathesis/schemathesis/issues/3028)

## [4.0.26](https://github.com/schemathesis/schemathesis/compare/v4.0.25...v4.0.26) - 2025-08-12

### :rocket: Added

- Support the `const`, `additionalItems`, `dependencies`, `if`, `then`, `else`, `patternProperties`, `propertyNames`, `contains`, keywords in top-level parameter schemas.
- **Coverage phase**: Generate values for empty schemas.
- **Coverage phase**: Generate values for `not` keyword and `false` JSON Schemas.

### :bug: Fixed

- **Coverage phase**: Error 'Path parameter is not defined' if the parameter schema is empty.
- Properly assign the "stateful" phase value in metadata of test cases generated during the stateful phase.
- False positive `API accepted schema-violating request` caused by passing security-related header via CLI during the stateful phase.

## [4.0.25](https://github.com/schemathesis/schemathesis/compare/v4.0.24...v4.0.25) - 2025-08-10

### :bug: Fixed

- `workers = "auto"` being incorrectly rejected in configuration files. [#3015](https://github.com/schemathesis/schemathesis/issues/3015)

### :wrench: Changed

- Improve error message for invalid `workers` values.

### :scroll: Documentation

- Add a search bar. [#3013](https://github.com/schemathesis/schemathesis/issues/3013)

### :racing_car: Performance

- Dramatically improved performance and memory usage. For the coverage phase expect order of magnitude improvements that scale with schema complexity.

Examples:
  - PetStore API: **12s -> 1.5s** (8x faster)
  - Complex endpoint schema with nested objects and 40+ fields: **330s -> 4.5s** (73x faster)

These improvements come from removing unnecessary memory allocations in unnecessary pretty-printing operations in Hypothesis.

## [4.0.24](https://github.com/schemathesis/schemathesis/compare/v4.0.23...v4.0.24) - 2025-08-09

### :bug: Fixed

- Internal error on incorrect value for `--tls-verify` when the schema URL is accessed via HTTPs. [#3007](https://github.com/schemathesis/schemathesis/issues/3007)

## [4.0.23](https://github.com/schemathesis/schemathesis/compare/v4.0.22...v4.0.23) - 2025-08-07

### :bug: Fixed

- False positives in `ensure_resource_availability` check by limiting it to 404 responses only.

## [4.0.22](https://github.com/schemathesis/schemathesis/compare/v4.0.21...v4.0.22) - 2025-08-07

### :bug: Fixed

- Parameter overrides replacing all explicit examples instead of merging with them. [#3000](https://github.com/schemathesis/schemathesis/issues/3000)
- Escape examples for path parameters. [#3003](https://github.com/schemathesis/schemathesis/issues/3003)

## [4.0.21](https://github.com/schemathesis/schemathesis/compare/v4.0.20...v4.0.21) - 2025-08-04

### :wrench: Changed

- Disable Hypothesis-level deadline for all Schemathesis tests.

## [4.0.20](https://github.com/schemathesis/schemathesis/compare/v4.0.19...v4.0.20) - 2025-08-04

### :bug: Fixed

- Internal error in the `ignored_auth` check in ASGI/WSGI integration.
- Handle octal escapes during updating quantifiers in regular expressions.
- Handle nested match groups during updating quantifiers in regular expressions.

## [4.0.19](https://github.com/schemathesis/schemathesis/compare/v4.0.18...v4.0.19) - 2025-08-03

### :bug: Fixed

- `AttributeError` during response conformance checks if the response schema contains an error in `properties` definition.

### :wrench: Changed

- Report schema errors in response definitions.

## [4.0.18](https://github.com/schemathesis/schemathesis/compare/v4.0.17...v4.0.18) - 2025-08-02

### :bug: Fixed

- Correctly merge quantifiers into regular expressions with anchors and a single literal.
- Internal error if a parameter schema contains `required` with a boolean value instead of an array.

### :wrench: Changed

- Do not show excessive warnings about unsupported regex in CLI during the coverage phase.

## [4.0.17](https://github.com/schemathesis/schemathesis/compare/v4.0.16...v4.0.17) - 2025-08-02

### :bug: Fixed

- Generating negative test cases incorrectly marked as invalid if `anyOf` or `oneOf` are present. [#2975](https://github.com/schemathesis/schemathesis/issues/2975)
- Set correct data generation mode for stateful test cases if after adding stateful data, a negative test case becomes positive. [#2983](https://github.com/schemathesis/schemathesis/issues/2983)

## [4.0.16](https://github.com/schemathesis/schemathesis/compare/v4.0.15...v4.0.16) - 2025-07-31

### :bug: Fixed

- Internal error if the stateful phase is used with `--generation-unique-inputs`. [#2977](https://github.com/schemathesis/schemathesis/issues/2977)
- Do not show auth headers for cases when the test case was sent specifically without auth.
- Do not show unnecessary auth warning if the only test that happened was for missing auth.

### :wrench: Changed

- Improve wording for authentication-related warning.

## [4.0.15](https://github.com/schemathesis/schemathesis/compare/v4.0.14...v4.0.15) - 2025-07-26

### :bug: Fixed

- Incorrect serialization of parameters with nested structures during the coverage phase. [#2966](https://github.com/schemathesis/schemathesis/issues/2966)

### :racing_car: Performance

- Improve performance for schemas with `multipleOf` during the coverage phase.

## [4.0.14](https://github.com/schemathesis/schemathesis/compare/v4.0.13...v4.0.14) - 2025-07-25

### :bug: Fixed

- Negative test cases with invalid parameters mistakenly becoming positive test cases. [#2900](https://github.com/schemathesis/schemathesis/issues/2900), [#2913](https://github.com/schemathesis/schemathesis/issues/2913)
- **CLI**: Avoid overriding config options with CLI default values. The CLI options have higher precedence only if explicitly specified.
- **CLI**: Gracefully handle non-existing config file for the `--config-file` CLI option.

## [4.0.13](https://github.com/schemathesis/schemathesis/compare/v4.0.12...v4.0.13) - 2025-07-24

### :bug: Fixed

- Honor filters defined via a config file in `pytest` integration.

## [4.0.12](https://github.com/schemathesis/schemathesis/compare/v4.0.11...v4.0.12) - 2025-07-21

### :wrench: Changed

- Display cURL code sample for application-level exceptions when using the ASGI / WSGI integration.

## [4.0.11](https://github.com/schemathesis/schemathesis/compare/v4.0.10...v4.0.11) - 2025-07-18

### :bug: Fixed

- Check for wildcard response keys when searching for response definitions. [#2960](https://github.com/schemathesis/schemathesis/discussions/2960)

## [4.0.10](https://github.com/schemathesis/schemathesis/compare/v4.0.9...v4.0.10) - 2025-07-17

### :bug: Fixed

- Negative test cases with invalid query parameters mistakenly becoming positive test cases.
- Support `x-examples` as a list for Open API 2.0.

### :wrench: Changed

- Display cURL code samples on more network errors. [#2940](https://github.com/schemathesis/schemathesis/issues/2940)

## [4.0.9](https://github.com/schemathesis/schemathesis/compare/v4.0.8...v4.0.9) - 2025-07-13

### :bug: Fixed

- Do not generate negative test cases during the coverage phase if the original schema accepts any value.

### :wrench: Changed

- Do not display API probing result in the test phases summary.
- Do not display API probing errors in CLI output. Treat errors as a missing capability.
- Display cURL code samples on more network errors. [#2940](https://github.com/schemathesis/schemathesis/issues/2940)

## [4.0.8](https://github.com/schemathesis/schemathesis/compare/v4.0.7...v4.0.8) - 2025-07-12

### :bug: Fixed

- Use `utf-8` encoding when generating JUnit reports.
- Properly display Schemathesis version in CLI.
- Test case metadata containing incorrect info about generated components causing false positive failures in `negative_data_rejection` and `positive_data_acceptance` checks. [#2900](https://github.com/schemathesis/schemathesis/issues/2900)
- Negative test cases with invalid query parameters mistakenly becoming positive test cases.

## [4.0.7](https://github.com/schemathesis/schemathesis/compare/v4.0.6...v4.0.7) - 2025-07-08

### :rocket: Added

- Support for `application/yaml` media type.

### :wrench: Changed

- Validate schema of YAML response.

## [4.0.6](https://github.com/schemathesis/schemathesis/compare/v4.0.5...v4.0.6) - 2025-07-07

### :bug: Fixed

- Use `utf-8` encoding when generating JUnit reports

### :wrench: Changed

- Consider connection error as a failed API probe. [#2935](https://github.com/schemathesis/schemathesis/issues/2935)

## [4.0.5](https://github.com/schemathesis/schemathesis/compare/v4.0.4...v4.0.5) - 2025-07-04

### :wrench: Changed

- Improve error messages for `negative_data_rejection` and `positive_data_acceptance` checks.

### :bug: Fixed

- Ignoring some string formats during positive test case generation in the coverage phase. [#2930](https://github.com/schemathesis/schemathesis/issues/2930)

## [4.0.4](https://github.com/schemathesis/schemathesis/compare/v4.0.3...v4.0.4) - 2025-07-02

### :wrench: Changed

- Show cURL commands on network timeouts.

### :bug: Fixed

- Empty path parameter in the negative tests. [#2912](https://github.com/schemathesis/schemathesis/issues/2912)
- Generating negative test cases where query parameters do not appear in the resulting URL making them positive. [#2900](https://github.com/schemathesis/schemathesis/issues/2900)

## [4.0.3](https://github.com/schemathesis/schemathesis/compare/v4.0.2...v4.0.3) - 2025-06-30

### :wrench: Changed

- **Pytest**: Cleaner error reporting for Schema-related errors (like unknown media type).

### :bug: Fixed

- **Pytest**: Issue where enabling or disabling checks via the config file had no effect.
- **Pytest**: Ignored `tls-verify`, `request-timeout`, `request-cert`, and `request-cert-key` options supplied via the config file.

## [4.0.2](https://github.com/schemathesis/schemathesis/compare/v4.0.1...v4.0.2) - 2025-06-15

### :bug: Fixed

- Don't send explicitly passed headers for the `missing_required_header` check. [#2898](https://github.com/schemathesis/schemathesis/issues/2898)

## [4.0.1](https://github.com/schemathesis/schemathesis/compare/v4.0.0...v4.0.1) - 2025-06-13

### :rocket: Added

- Config file validation for `operations` that don't include any configuration options.

### :bug: Fixed

- **CLI**: Combining `--include-*` & `--exclude-*`. [#2894](https://github.com/schemathesis/schemathesis/issues/2894)
- Combining CLI filter options with config file-based filtering.

## [4.0.0](https://github.com/schemathesis/schemathesis/compare/v4.0.0-beta.1...v4.0.0) - 2025-06-10

This release only includes documentation & URLs updates.

Check the [Migration Guide](https://github.com/schemathesis/schemathesis/blob/master/MIGRATION.md) for key changes.

## [4.0.0-beta.1](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.12...v4.0.0-beta.1) - 2025-06-07

### :rocket: Added

- Support for validating `requests` / `httpx` / `werkzeug` responses in `Case.validate_response`. [#1718](https://github.com/schemathesis/schemathesis/issues/1718)

### :wrench: Changed

- Generate at least one non-NULL character in path parameters. [#2790](https://github.com/schemathesis/schemathesis/issues/2790)
- Improved failure messages for `unsupported_method` and `missing_required_header` checks.
- Restore `Case.formatted_path`.
- Update serialization error messages.
- Update documentation links in error messages.
- Improved failure messages for `ignored_auth`. [#2779](https://github.com/schemathesis/schemathesis/issues/2779)
- Do not show the "Missing test data" warning if stateful testing has non-404 responses. [#2795](https://github.com/schemathesis/schemathesis/issues/2795)
- Restore support for validating `requests` / `httpx` / `werkzeug` responses in `validate_response` and `is_response_valid`.
- Rename `is_response_valid` to `is_valid_response` for consistency with other functions in the codebase.
- Change default values for `query` / `path_parameters` / `headers` / `cookies` to an empty dict instead of `None`.
- **INTERNAL**: Add `Case.__slots__`.

### :bug: Fixed

- Internal error during negative testing in some cases on Open API 3.1.
- **Pytest**: not using all built-in checks by default.
- **Pytest**: Ignored `headers` from config file.
- **Pytest**: Ignored `basic_auth` from config file.
- **Pytest**: Ignored Hypothesis settings from config file.
- Make header overrides case-insensitive.
- Incorrect auth detection in `ignored_auth` when it is passed to `call` or `call_and_validate`. [#2846](https://github.com/schemathesis/schemathesis/issues/2846)
- Incorrect check for cookie and query param based authorization in `ignored_auth`.
- Do not include `parameters` in the error message about missing HTTP method.

### :fire: Removed

- `Schema.add_link`. Adjust your API schema manually instead.
- `Schema.configure`. Use the config file instead. If you used to pass `app` to `Schema.configure`, pass it to `Case.call` or `Case.call_and_validate` instead.
- `@schema.override`. Use `parameters` configuration option instead.

Change this:

```python
@schema.override(path_parameters={"user_id": 42})
```

To:

```toml
parameters = { user_id = 42 }
```

## [4.0.0-alpha.12](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.11...v4.0.0-alpha.12) - 2025-06-02

This release features rewritten documentation, now live at https://schemathesis.github.io/schemathesis/

What's included:

- Quick Start Guide and tutorial
- 8 practical how-to guides
- Core concepts and architecture explanations
- Complete CLI, configuration, and Python API reference

Coming in the next release:

- Pytest integration guide
- Remaining pytest-specific API documentation

This should be the final alpha release. Going forward, I'll focus on documentation improvements, feature polish, and providing a migration guide for the stable release.

### :rocket: Added

- A way to configure status codes for the `not_a_server_error` check. [#2539](https://github.com/schemathesis/schemathesis/issues/2539)
- `@schemathesis.serializer` decorator as a way to serialize data of media types not supported by Schemathesis.

### :bug: Fixed

- **Coverage phase**: Incorrect reference resolution scope during test generation
- Do not show the `operation returned only 4xx responses during unit tests` warning if the API operation only returned HTTP 500 responses.
- Internal error inside `ignored_auth` in negative testing mode.
- Do not show additional Hypothesis notes on errors during CLI execution.
- Internal error on `ChunkedEncodingError`.
- Headers automatically added by HTTP libraries (e.g., `Accept`) are now correctly omitted during negative testing for missing required headers.

### :wrench: Changed

- Run positive and negative tests by default.
- Add timestamps to report filenames to avoid rewriting exiting report in subsequent runs.
- Coverage phase no longer emits duplicate query parameter names by default. The `phases.coverage.generate-duplicate-query-parameters` config option allows for controlling this behavior.
- Report cURL commands for some network-level errors (connection resets, server crashes). [#2709](https://github.com/schemathesis/schemathesis/issues/2709)
- Cleanup pytest output. [#2714](https://github.com/schemathesis/schemathesis/issues/2714)
- Clarify warnings and make them configurable. [#2761](https://github.com/schemathesis/schemathesis/issues/2761)
- Rename entities related to Targeted Property-based testing. `schemathesis.target` -> `schemathesis.metric`, `TargetContext` -> `MetricContext`

### :fire: Removed

- `--contrib-openapi-fill-missing-examples`. Use `[phases.examples]` configuration table instead:

```toml
[phases.coverage]
fill-missing = true
```

## [4.0.0-alpha.11](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.10...v4.0.0-alpha.11) - 2025-05-26

### :rocket: Added

Introducing `schemathesis.toml` as a configuration file for Schemathesis.

It provides fine-grained control over individual API operations and supports multi-project configurations. Global settings go at the top level, with dedicated sections for operations and projects.

CLI options override configuration file settings when specified.

Example:

```toml
# Default settings for any project
base-url = "https://api.example.com"

# Settings specific to `GET /users`
[[operations]]
include-name = "GET /users"
request-timeout = 5.0

# Specific to Payments API matched by `info.title`
[[project]]
title = "Payment Processing API"
base-url = "https://payments.example.com"
workers = 4
```

You can also use environment variable substitution for string values:

```toml
headers = { Authorization = "Bearer ${API_TOKEN}" }
```

- Stabilized `positive_data_acceptance` and `missing_required_header` checks.

### :bug: Fixed

- **Coverage Phase**:
    - Do not generate empty path parameters.
    - Skip empty string examples for path parameters.
    - Generate default values if examples are incorrect or inappropriate for their location.
    - Avoid duplicate positive test cases for string & numeric values in some scenarios.
    - Avoid duplicate negative test cases for objects in some scenarios.
    - Internal error caused by generating invalid header values.
    - Internal error on `maxItems` & unsupported `pattern` combination.
    - Incorrect generation mode in generated test cases which caused false positive in `positive_data_acceptance`.
    - Generating strings of incorrect length on certain `pattern` & `maxLength` combinations.
- Do not trigger `positive_data_acceptance` on 5xx responses.
- Support for Hypothesis `>6.131.14`.
- Internal error on CTRL-C when running API probes.

### :wrench: Changed

- Enable all available checks by default.
- Do not fallback to GraphQL loading if schema location ends with `openapi.json` and similar filenames. [#2757](https://github.com/schemathesis/schemathesis/issues/2757)
- **INTERNAL**: Ignore deprecation warnings from `jsonschema`.

### :fire: Removed

- `--experimental` CLI option. All experimental features have been stabilized.
- `--experimental-coverage-unexpected-methods` CLI option. Use `[phases.coverage]` configuration table instead:

```toml
[phases.coverage]
unexpected-methods = ["PATCH"]
```

- `--experimental-missing-required-header-allowed-statuses` CLI option. Use `[checks.missing_required_header]` configuration table instead:

```toml
[checks.missing_required_header]
expected-statuses = [200, 201, 202]
```

- `--experimental-positive-data-acceptance-allowed-statuses` CLI option. Use `[checks.positive_data_acceptance]` configuration table instead:

```toml
[checks.positive_data_acceptance]
expected-statuses = [200, 201, 202]
```

- `--experimental-negative-data-rejection-allowed-statuses` CLI option. Use `[checks.negative_data_rejection]` configuration table instead:

```toml
[checks.negative_data_rejection]
expected-statuses = [200, 201, 202]
```

- `--set-{header,cookie,path,query}` CLI options. Use parameter overrides in the configuration file instead:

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

## [4.0.0-alpha.10](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.9...v4.0.0-alpha.10) - 2025-05-07

### :bug: Fixed

- Generate negative test cases for large nested arrays during the coverage phase.
- Generate strings larger than 10000 characters during the coverage phase.
- Internal error on building a JUnit report if the same failures appear multiple times across multiple test phases. [#2814](https://github.com/schemathesis/schemathesis/issues/2814)

## [4.0.0-alpha.9](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.8...v4.0.0-alpha.9) - 2025-05-06

### :wrench: Changed

- Support basic canonicalisation of regex patterns. For example, `[\\W\\w]` could be replaced with `.` in some scenarios.

### :bug: Fixed

- Missing reference resolution scope when serializing `multipart` payloads. [#2776](https://github.com/schemathesis/schemathesis/issues/2776)
- Compatibility with hypothesis >= 6.131.4. [#2797](https://github.com/schemathesis/schemathesis/issues/2797)
- Cover more nested `enum` values during the coverage phase.
- Avoid extremely slow generation of large strings combined with `patterns` during the coverage phase.
- Generate objects during the coverage phase even if `"type": "object"` is not present.
- Generate empty strings in more cases during the coverage phase.
- Generate nested `items` during the coverage phase.
- Generate large arrays during the coverage phase.

## [4.0.0-alpha.8](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.7...v4.0.0-alpha.8) - 2025-04-05

### :rocket: Added

- Additional `base_url` validation for `BaseSchema.configure` method.
- Temporary `SCHEMATHESIS_DISABLE_COVERAGE` environment variable so the coverage phase can be disabled for the pytest integration.

### :wrench: Changed

- **INTERNAL**: Use `str` in enums.

### :bug: Fixed

- Do not mutate `pattern` keywords in response schema validation. [#2749](https://github.com/schemathesis/schemathesis/issues/2749)
- Support for async schema fixtures in `schemathesis.pytest.from_fixture`.
- Generate empty header values during the coverage phase.
- Correctly handle second CTRL-C when waiting for worker threads.
- Generate negative values for `minItems` & `maxItems` during the coverage phase.
- Use `default` value as valid input during the coverage phase.
- Unknown `multipart/form-data` fields not added to the final test case payload.
- Generate a non-empty string for negative testing of `type: string` enums during the coverage phase.
- Export `HookContext` & `BaseSchema` as a part of the public Python API.

## [4.0.0-alpha.7](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.6...v4.0.0-alpha.7) - 2025-03-21

### :rocket: Added

-   `--experimental-coverage-unspecified-methods`
    CLI option that accept a comma separated list of HTTP methods to use
    when generating test cases with methods not specified in the API
    during the **coverage** phase.

## [4.0.0-alpha.6](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.5...v4.0.0-alpha.6) - 2025-03-20

### :bug: Fixed

-   Incorrect quantifiers merging for patterns involving single-element
    set of characters like `[+]`.
-   Internal error in the coverage phase due to incorrect example value
    extraction.
-   If the generated query parameter value is an empty object, send it
    as an empty string.

## [4.0.0-alpha.5](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.4...v4.0.0-alpha.5) - 2025-02-23

This release introduces a new phase management system for CLI that
simplifies test execution control and separates unit testing into
different stages.

Phase configuration changes:

-   `examples` (formerly `explicit`): Runs examples specified in the API
    schema
-   `fuzzing` (formerly `generate`): Testing with randomly generated
    test cases
-   `coverage`: Deterministic testing of schema constraints and boundary
    values
-   `reuse` and `shrink` remain enabled by default. Disable via
    `--generation-database=none` and `--no-shrink`.
-   `target` phase available via `--generation-maximize=<METRIC>`

**NOTE**: Pytest integration does not currently have a way to disable
the coverage phase. Python API support is planned for future releases.

### :rocket: Added

-   Warning for 4xx-only operations during unit tests to help identify
    configuration issues.

### :wrench: Changed

-   Separate `coverage` and `examples` into independent testing phases.
-   Replace `--hypothesis-phases` with `--phases`.
-   Do not report `unsupported_method` failure if the API returned HTTP
    200 on OPTIONS request.
-   Add HTTP 406 status to the list of status codes that are expected
    for negative test cases.
-   The experimental `--experimental-no-failfast` option has been
    stabilized as `--continue-on-failure`. This option ensures all test
    cases within a scenario are executed, even if failures occur.

### :bug: Fixed

-   **Coverage phase**: Missing test case metadata leading to some
    failures not being detected.
-   **Coverage phase**: Missing parameter overrides.
-   **Coverage phase**: Custom auth implementation not applied to test
    cases.
-   **Coverage phase**: Not applying parameter serialization rules
    during test generation.
-   Incorrect quantifiers merging for some patterns. [#2732](https://github.com/schemathesis/schemathesis/issues/2732)
-   Showing `1 errors` instead of `1 error` in CLI output.

### :fire: Removed

-   `--hypothesis-no-phases`.
-   `--exitfirst`. Use `--max-failures=1` instead.

## [4.0.0-alpha.4](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.3...v4.0.0-alpha.4) - 2025-02-03

### :rocket: Added

-   `--report` unified reporting system with multiple format support.
-   `--report-dir` for centralized report storage.
-   Display Open API link definition & extraction errors in CLI output.

### :wrench: Changed

-   Rename `--generation-optimize` to `--generation-maximize`
-   Rename `--generation-mode` to `-m/--mode`
-   Rename `--generation-max-examples` to `-n/--max-examples`
-   Rename `--junit-xml` to `--report=junit`
-   Rename `--cassette-*` options to `--report=vcr/har` with
    format-specific paths
-   Replace `shrink` in `--hypothesis-phases` with a separate
    `--no-shrink` option
-   Simplify help messages for filtering options.
-   Add display of selected operations count in CLI.
-   Improve state machine generation by prioritizing reliable API entry
    points over random operations.
-   Make operation filtering independent of API base path for more
    predictable behavior.
-   Improve error message for malformed JSON responses.
-   Return `UNRESOLVABLE` sentinel instead of an empty string when Open
    API runtime expressions can't be evaluated (e.g., when
    `$response.body#/id` is not found)
-   **BREAKING**: The `validate_response` method in state machines now
    accepts the same keyword arguments as `call`. If you've overridden
    this method, update its signature to include `**kwargs`.

### :bug: Fixed

-   Handling of multiple API links pointing to the same operation with
    different parameters.
-   **CLI**: Make exact method filters case-insensitive.
-   Internal error in coverage phase when a parameter mixes keywords for
    different types.
-   Skip irrelevant checks for "Unspecified HTTP method" coverage
    scenarios.
-   Handle `verify=False` properly when specified via `get_call_kwargs`
    on a state machine. [#2713](https://github.com/schemathesis/schemathesis/issues/2713)
-   Preserve test data when unit tests are interrupted via CTRL-C.

### :fire: Removed

-   `--cassette-format` (replaced by `--report`).

## [4.0.0-alpha.3](https://github.com/schemathesis/schemathesis/compare/v4.0.0-alpha.2...v4.0.0-alpha.3) - 2025-01-27

### :rocket: Added

-   Add `LoadingStarted` & `LoadingFinished` to the public API.
-   Display the random generator seed in CLI output.

### :wrench: Changed

-   Improve control over API calls in stateful testing to make test
    scenarios more diverse.
-   Improve error message in CLI when the schema has no Open API links.
-   Improve error message in CLI when the schema contains incorrect Open
    API links.
-   Display the number of covered, selected, and total Open API links in
    stateful testing output.
-   Vary random seed in subsequent state machine re-runs to avoid
    repeating all previous sequences.

### :bug: Fixed

-   Handling of complex regex patterns with multiple quantifiers to
    respect length constraints during test generation.
-   Internal error during the coverage phase if negated parameter has no
    `type`.
-   Internal error in CLI if run with `PYTHONIOENCODING` environment
    variable that is not `utf8`.
-   Overriding of multiple incoming links defined for the same status
    code in OpenAPI specification.
-   Support for API links where operations can form a cycle (e.g.,
    DELETE -\> POST -\> DELETE).
-   Incorrect Open API link selection when target operations are
    filtered out.
-   False positive in the `ensure_resource_availability` check.
-   Calculating the number of Open API links selected for testing.

## [4.0.0-alpha.2](https://github.com/schemathesis/schemathesis/compare/v4.0.0a1...v4.0.0-alpha.2) - 2025-01-20

### :rocket: Added

-   Improved visibility into Open API link extraction success/failure
    status [#823](https://github.com/schemathesis/schemathesis/issues/823)

### :wrench: Changed

-   Unified test progress display with multi-spinner interface and
    single progress bar [#2372](https://github.com/schemathesis/schemathesis/issues/2372)
-   Optimized stateful testing by generating only required test data for
    Open API links.
-   Cleaner display of schema loading errors.

### :bug: Fixed

-   More accurate exception deduplication based on source location
    instead of messages.
-   Stricter validation of `--include-*` and `--exclude-*` CLI options.

## [4.0.0a1](https://github.com/schemathesis/schemathesis/compare/v3.39.6...v4.0.0a1) - 2025-01-15

I'm releasing Schemathesis 4.0.0a1 - the biggest change in the project's
history. I've rewritten major parts of the core engine, Python API, and
pytest integration from scratch to enable features that were impossible
to implement before. While this means removing some functionality
temporarily, it was necessary to clean up four years of accumulated
hacks and create a more solid foundation.

This is an alpha release - expect breaking changes and missing features.
If you're using Schemathesis in production, stick with 3.x for now. The
documentation is outdated, and I'll update it as the new architecture
stabilizes.

I'd really appreciate your feedback at [this GitHub
Discussion](https://github.com/schemathesis/schemathesis/discussions/2677) -
it will help shape the path to stable 4.0. A detailed migration guide
and complete changelog will follow.

### :rocket: Added

-   New test phases system with `--phases`
    CLI option to control unit & stateful testing.

### :racing_car: Performance

-   Up to 3x faster test execution.
-   Up to 15x lower memory usage.

### :wrench: Changed

-   Schema loaders reorganized with namespaces:
    -   `schemathesis.from_uri` → `schemathesis.openapi.from_url`
    -   `schemathesis.from_pytest_fixture` →
        `schemathesis.pytest.from_fixture`
-   Response handling: Custom checks now receive Schemathesis'
    `Response` class instead of `requests.Response`.
-   Payload serialization: Decorators per transport replace single class
    implementation.
-   CLI: Updated header & summary style.
-   Sanitization: Direct arguments in
    `schemathesis.sanitization.configure` instead of `Config` instance.

**Renamed CLI Options**

-   `--data-generation-methods` →
    `--generation-mode`
-   `--targets` →
    `--generation-optimize`
-   `--hypothesis-derandomize` →
    `--generation-deterministic`
-   `--hypothesis-database` →
    `--generation-database`
-   `--hypothesis-seed` →
    `--generation-seed`
-   `--contrib-unique-data` →
    `--generation-unique-inputs`
-   `--hypothesis-max-examples` →
    `--generation-max-examples`
-   `--sanitize-output` →
    `--output-sanitize`
-   `--hypothesis-suppress-health-check` →
    `--suppress-health-check`

### :fire: Removed

-   `aiohttp` integration.
-   Old-style stateful runner (new one is now default).
-   Schemathesis.io integration & `--report` option (local HTML reports
    coming later).
-   FastAPI fixups.
-   Python code samples (only cURL now).
-   Python 3.8 support.
-   Support for `pytest<7.0`.
-   CLI Options: `--endpoint`, `--method`, `--tag`, `--operation-id`,
    `--skip-deprecated-operations`, `--show-trace`,
    `--debug-output-file`, `--hypothesis-deadline`,
    `--hypothesis-report-multiple-bugs`, `--hypothesis-verbosity`,
    `--store-network-log`, `--pre-run`, `--dry-run`,
    `--contrib-openapi-formats-uuid`, `--validate-schema`.
-   Most loader configuration moved to `schema.configure` method.
-   `add_case` hook.
-   `schemathesis.contrib.unique_data`.
-   Single argument `AuthProvider.get`.
-   `schemathesis.runner.prepare` (use
    `schemathesis.engine.from_schema`).
-   `schemathesis replay` command.
-   Stateful testing summary (coming later).
-   `SCHEMA_ANALYSIS` experimental feature.

## [3.39.9](https://github.com/schemathesis/schemathesis/compare/v3.39.8...v3.39.9) - 2025-02-01

### :bug: Fixed

-   Internal error in coverage phase when a parameter is mixing keywords
    for different types.
-   Do not run irrelevant checks on "Unspecified HTTP method" type of
    coverage scenarios.
-   Ignoring `verify=False` when specified via `get_call_kwargs` on a
    state machine. [#2713](https://github.com/schemathesis/schemathesis/issues/2713)

### :wrench: Changed

-   Slightly improve the error message on malformed JSON.

## [3.39.8](https://github.com/schemathesis/schemathesis/compare/v3.39.7...v3.39.8) - 2025-01-25

### :bug: Fixed

-   Handling of complex regex patterns with multiple quantifiers to
    respect length constraints during test generation.
-   Internal error during the coverage phase if negated parameter has no
    `type`.

## [3.39.7](https://github.com/schemathesis/schemathesis/compare/v3.39.6...v3.39.7) - 2025-01-16

### :wrench: Changed

-   Rebuild Docker `stable` with the v3 branch.

## [3.39.6](https://github.com/schemathesis/schemathesis/compare/v3.39.5...v3.39.6) - 2025-01-12

### :wrench: Changed

-   Add HTTP 428 status to the allowed status list of the
    `negative_data_rejection` check. [#2669](https://github.com/schemathesis/schemathesis/issues/2669)

## [3.39.5](https://github.com/schemathesis/schemathesis/compare/v3.39.4...v3.39.5) - 2024-12-27

### :rocket: Added

-   Experimental `unsupported_method` check.

### :wrench: Changed

-   Always expect HTTP 401 for the `Authorization` header in the
    experimental `missing_required_header` check.
-   Do not make HEAD request for "Unspecified HTTP method".

## [3.39.4](https://github.com/schemathesis/schemathesis/compare/v3.39.3...v3.39.4) - 2024-12-26

### :bug: Fixed

-   `TypeError` on extracting explicit examples.

## [3.39.3](https://github.com/schemathesis/schemathesis/compare/v3.39.2...v3.39.3) - 2024-12-24

### :bug: Fixed

-   Code sample containing incorrect HTTP method for the
    `Unspecified HTTP method` case in the coverage phase.
-   `TypeError` on some `x-www-form-urlencoded` payloads during the
    coverage phase.

## [3.39.2](https://github.com/schemathesis/schemathesis/compare/v3.39.1...v3.39.2) - 2024-12-23

### :wrench: Changed

-   Update upper bound on `pytest-subtests` to `<0.15.0`.
-   Adjust JUnit XML output so it is properly displayed by Jenkins.

### :bug: Fixed

-   Do not report 5XX responses in `use_after_free` as they don't
    indicate the presence of the previously deleted resource.
-   Deduplicate test cases in JUnit XML report.

### :racing_car: Performance

-   Faster iteration over API operations.

## [3.39.1](https://github.com/schemathesis/schemathesis/compare/v3.39.0...v3.39.1) - 2024-12-17

### :bug: Fixed

-   False positive in the `ensure_resource_availability` check.
-   XML serialization no longer produces duplicate attributes.

## [3.39.0](https://github.com/schemathesis/schemathesis/compare/v3.38.10...v3.39.0) - 2024-12-16

### :rocket: Added

-   `--experimental-no-failfast` CLI option to make Schemathesis
    continue testing an API operation after a failure is found.

### :bug: Fixed

-   Avoid writing unbounded prefixes in XML serialization.

### :wrench: Changed

-   Escape XML entities instead of rejecting invalid ones.

## [3.38.10](https://github.com/schemathesis/schemathesis/compare/v3.38.9...v3.38.10) - 2024-12-11

### :bug: Fixed

-   Ignored request-related configuration inside the `ignored_auth`
    check. [#2613](https://github.com/schemathesis/schemathesis/issues/2613)

## [3.38.9](https://github.com/schemathesis/schemathesis/compare/v3.38.8...v3.38.9) - 2024-12-02

### :bug: Fixed

-   `UnicodeEncodeError` when sending a request during the coverage
    phase.
-   Duplicated test cases for missing required headers during the
    coverage phase.

## [3.38.8](https://github.com/schemathesis/schemathesis/compare/v3.38.7...v3.38.8) - 2024-11-28

### :bug: Fixed

-   `UnicodeEncodeError` when sending a request during the coverage
    phase.
-   Duplicated test cases for missing required headers during the
    coverage phase.
-   Generating positive test cases when they are explicitly excluded via
    configuration during the coverage phase.

## [3.38.7](https://github.com/schemathesis/schemathesis/compare/v3.38.6...v3.38.7) - 2024-11-16

### :rocket: Added

-   Generating duplicate query parameters during the coverage phase.
-   Generating cases with arbitrary HTTP methods during the coverage
    phase.

### :bug: Fixed

-   Not sending negated query parameters in some cases during the
    coverage phase.
-   Incorrect `data_generation_method` reported during the coverage
    phase in some cases.

## [3.38.6](https://github.com/schemathesis/schemathesis/compare/v3.38.5...v3.38.6) - 2024-11-12

### :rocket: Added

-   Support arrays for headers & path parameters during the coverage
    phase.

### :wrench: Changed

-   Make the `ignored_auth` stricter by always checking for the 401
    status exactly instead of any non-200.

### :bug: Fixed

-   Missed generating booleans in some cases during the coverage phase.
-   Populate `meta.parameter` in more cases during the coverage phase.
-   Incorrect quantifiers merging for some regex patterns.

## [3.38.5](https://github.com/schemathesis/schemathesis/compare/v3.38.4...v3.38.5) - 2024-10-30

### :bug: Fixed

-   Compatibility with Hypothesis \> 6.115.6. [#2565](https://github.com/schemathesis/schemathesis/issues/2565)

## [3.38.4](https://github.com/schemathesis/schemathesis/compare/v3.38.3...v3.38.4) - 2024-10-29

### :wrench: Changed

-   Generate more negative combinations during the coverage phase.

## [3.38.3](https://github.com/schemathesis/schemathesis/compare/v3.38.2...v3.38.3) - 2024-10-26

### :wrench: Changed

-   Generate more negative combinations during the coverage phase.
-   Ensure text description is always present for test cases in the
    coverage phase.

## [3.38.2](https://github.com/schemathesis/schemathesis/compare/v3.38.1...v3.38.2) - 2024-10-22

### :bug: Fixed

-   Internal error on generating missed required path parameter during
    the coverage phase.

## [3.38.1](https://github.com/schemathesis/schemathesis/compare/v3.38.0...v3.38.1) - 2024-10-21

### :rocket: Added

-   Generating test cases with missing required parameters during the
    coverage phase.
-   Store information about what parameter is mutated during the
    coverage phase.

### :wrench: Changed

-   Adjust the `negative_data_rejection` config to include fewer 4XX
    status codes (400, 401, 403, 404, 422).

## [3.38.0](https://github.com/schemathesis/schemathesis/compare/v3.37.1...v3.38.0) - 2024-10-21

### :rocket: Added

-   Support negative cases for `items` and `patternProperties` during
    the coverage phase.
-   Location information for all negative values generated at the
    coverage phase.
-   Python 3.13 support.

### :wrench: Changed

-   Ensure `minLength` & `maxLength` are taken into account when
    generating negative cases with `pattern` during the coverage phase.

### :bug: Fixed

-   Passing `additional_checks` & `excluded_checks` to
    `Case.call_and_validate`.
-   Not generating some negative patterns during the coverage phase.
-   Internal error on unsupported regex in the coverage phase.
-   False positive in `ignored_auth` if auth is provided via
    `--set-query` or `--set-cookie`.
-   `ignored_auth` not working under `pytest`.

### :racing_car: Performance

-   Major speedup for the coverage phase.

## [3.37.1](https://github.com/schemathesis/schemathesis/compare/v3.37.0...v3.37.1) - 2024-10-17

### :bug: Fixed

-   Performance regression caused by adjusted pretty-printing logic in
    `Hypothesis`. [#2507](https://github.com/schemathesis/schemathesis/issues/2507)

## [3.37.0](https://github.com/schemathesis/schemathesis/compare/v3.36.4...v3.37.0) - 2024-10-09

### :rocket: Added

-   Support for `pytest-subtests` up to `0.14`.
-   Experimental "Positive Data Acceptance" check to verify that
    schema-conforming data receives 2xx status responses. Enable with
    `--experimental=positive_data_acceptance`
-   Experimental CLI options to configure the `negative_data_rejection`
    check.
-   More negative string combinations with patterns in the coverage
    phase.

### :bug: Fixed

-   Internal error in conditional hooks.
-   Negative test cases for patterns in the coverage phase.

## [3.36.4](https://github.com/schemathesis/schemathesis/compare/v3.36.3...v3.36.4) - 2024-10-05

### :bug: Fixed

-   False positive for `ignored_auth` when used in stateful test runner. [#2482](https://github.com/schemathesis/schemathesis/issues/2482)
-   Open Api 3.1 spec using `$ref` in a path is incorrectly validated as invalid. [#2484](https://github.com/schemathesis/schemathesis/issues/2484)
-   Properly serialize `seed` in cassettes if `--hypothesis-derandomize` is present.

### :racing_car: Performance

-   Improvements for the coverage phase.

## [3.36.3](https://github.com/schemathesis/schemathesis/compare/v3.36.2...v3.36.3) - 2024-09-29

### :rocket: Added

-   Meta information about generated data in the coverage phase.

## [3.36.2](https://github.com/schemathesis/schemathesis/compare/v3.36.1...v3.36.2) - 2024-09-26

### :wrench: Changed

-   Merge `minLength` & `maxLength` into `pattern` to avoid extremely
    slow generation in most popular cases.
-   Avoid generating `{` and `}` for path parameters.
-   Generate all negative types in the coverage phase.

### :bug: Fixed

-   Internal error on incorrect examples during the coverage phase.

## [3.36.1](https://github.com/schemathesis/schemathesis/compare/v3.36.0...v3.36.1) - 2024-09-23

### :wrench: Changed

-   Use `requestBody` examples as the source of valid inputs during the
    coverage phase.
-   Reuse top-level schema examples in more places during the coverage
    phase.
-   Generate more combinations of optional parameters during the
    coverage phase.

### :bug: Fixed

-   `ignored_auth` false positives on custom auth and explicit `--auth`
    CLI option. [#2462](https://github.com/schemathesis/schemathesis/issues/2462)
-   Avoid skipping string generation if they have `pattern` during the
    coverage phase.

## [3.36.0](https://github.com/schemathesis/schemathesis/compare/v3.35.5...v3.36.0) - 2024-09-15

### :rocket: Added

-   Reimplementation of test case deduplication in CLI. It effectively
    un-deprecates the `--contrib-unique-data` CLI option.
-   Extend `ignored_auth` to check for incorrect auth.
-   More `properties` combinations for the coverage phase.
-   Use the `default` field as a source of
    valid inputs during the coverage phase.

### :wrench: Changed

-   Add `ctx` as the first argument for all checks. This is a step
    towards checks that cover multiple responses at once.
-   Validate custom check function signatures.

### :wastebasket: Deprecated

-   Custom checks that do not accept `ctx` as the first argument.

### :bug: Fixed

-   Avoid running checks twice in new-style stateful tests.
-   Missing `timeout` in certain situations when loading the schema from
    the network.
-   Ignoring `with_security_parameters` in runner in some cases.

## [3.35.5](https://github.com/schemathesis/schemathesis/compare/v3.35.4...v3.35.5) - 2024-09-08

### :wrench: Changed

-   Extend explicit examples discovery mechanism by checking response
    examples.
-   Saving the generated data into a cassette when `--dry-run` is
    provided. [#1423](https://github.com/schemathesis/schemathesis/issues/1423)
-   Saving timeouted requests into a cassette.

### :bug: Fixed

-   Support non-Starlette ASGI apps in more places.

## [3.35.4](https://github.com/schemathesis/schemathesis/compare/v3.35.3...v3.35.4) - 2024-09-05

### :bug: Fixed

-   Missed `example` field in the coverage phase.

## [3.35.3](https://github.com/schemathesis/schemathesis/compare/v3.35.2...v3.35.3) - 2024-09-05

### :wrench: Changed

-   Use more explicit examples in the coverage phase.
-   Make CLI options help more readable.

### :bug: Fixed

-   Ignored `generation_config` in explicit example tests when it is
    explicitly passed to the test runner.
-   Incomplete header values in some serialization cases.

## [3.35.2](https://github.com/schemathesis/schemathesis/compare/v3.35.1...v3.35.2) - 2024-09-01

### :wrench: Changed

-   Restructure the `st run --help` output.
-   Use explicit examples in the coverage phase.

### :bug: Fixed

-   Ensure that the `-D` CLI option is respected in the coverage phase.
-   Prevent stateful tests failing with `Unsatisfiable` if it they
    previously had successfully generated test cases.

## [3.35.1](https://github.com/schemathesis/schemathesis/compare/v3.35.0...v3.35.1) - 2024-08-27

### :rocket: Added

-   New `phase` field to VCR cassettes to indicate the testing phase of
    each recorded test case.

### :bug: Fixed

-   Internal errors in the experimental "coverage" phase.
-   Missing `Case.data_generation_method` in test cases generated during
    the coverage phase.
-   Incorrect header values generated during the coverage phase.

## [3.35.0](https://github.com/schemathesis/schemathesis/compare/v3.34.3...v3.35.0) - 2024-08-25

### :rocket: Added

-   **EXPERIMENTAL**: New "coverage" phase in the test runner. It aims
    to explicitly cover common test scenarios like missing required
    properties, incorrect types, etc. Enable it with
    `--experimental=coverage-phase`
-   Extending CLI with custom options and CLI handlers via hooks.

## [3.34.3](https://github.com/schemathesis/schemathesis/compare/v3.34.2...v3.34.3) - 2024-08-24

### :wrench: Changed

-   Adjust the distribution of negative test cases in stateful tests so
    they are less likely to occur for starting transitions.

## [3.34.2](https://github.com/schemathesis/schemathesis/compare/v3.34.1...v3.34.2) - 2024-08-20

### :bug: Fixed

-   Not using the proper session in the `ignored_auth` check. [#2409](https://github.com/schemathesis/schemathesis/issues/2409)
-   WSGI support for `ignored_auth`.

## [3.34.1](https://github.com/schemathesis/schemathesis/compare/v3.34.0...v3.34.1) - 2024-08-20

### :bug: Fixed

-   Error in `response_header_conformance` if the header definition is
    behind `$ref`. [#2407](https://github.com/schemathesis/schemathesis/issues/2407)

## [3.34.0](https://github.com/schemathesis/schemathesis/compare/v3.33.3...v3.34.0) - 2024-08-17

### :rocket: Added

-   The `ensure_resource_availability` check. It verifies that a freshly
    created resource is available in related API operations.
-   The `ignored_auth` check. It verifies that the API operation
    requires the specified authentication.
-   Enable string format verification in response conformance checks. [#787](https://github.com/schemathesis/schemathesis/issues/787)
-   Control over cache key in custom auth implementation. [#1775](https://github.com/schemathesis/schemathesis/issues/1775)
-   The `--generation-graphql-allow-null` CLI option that controls
    whether `null` should be used for optional arguments in GraphQL
    queries. Enabled by default. [#1994](https://github.com/schemathesis/schemathesis/issues/1994)
-   Filters for hooks. [#1852](https://github.com/schemathesis/schemathesis/issues/1852)
-   Verify header schema conformance. [#796](https://github.com/schemathesis/schemathesis/issues/796)

### :wrench: Changed

-   Pass default stateful test runner config to `TestCase` used by
    `pytest` & `unittest` integration.
-   Rework transitions in stateful tests in order to reduce the number
    of unhelpful API calls.
-   Improve error message when `base_url` is missing for a schema loaded
    from a file.

### :bug: Fixed

-   Missing sanitization in new-style stateful tests.
-   Missing new-style stateful testing results in JUnit output.
-   Internal error when handling an exception inside a hook for a
    GraphQL schema.
-   Filters being ignored in the old-style stateful test runner. [#2376](https://github.com/schemathesis/schemathesis/issues/2376)
-   Missing sanitization for query parameters in code samples.

## [3.33.3](https://github.com/schemathesis/schemathesis/compare/v3.33.2...v3.33.3) - 2024-07-29

### :bug: Fixed

-   Incorrect default deadline for stateful tests in CLI.
-   Incorrect handling of `allOf` subschemas in testing explicit
    examples. [#2375](https://github.com/schemathesis/schemathesis/issues/2375)

### :wrench: Changed

-   Reduce the default stateful step count from 50 to 10. It increases
    the variety of the generated API call sequences.

## [3.33.2](https://github.com/schemathesis/schemathesis/compare/v3.33.1...v3.33.2) - 2024-07-27

### :bug: Fixed

-   Internal error in stateful testing.
-   Internal error in CLI output when some of test cases has no
    responses due to timeout. [#2373](https://github.com/schemathesis/schemathesis/issues/2373)

## [3.33.1](https://github.com/schemathesis/schemathesis/compare/v3.33.0...v3.33.1) - 2024-07-22

### :bug: Fixed

-   Ignoring nested examples. [#2358](https://github.com/schemathesis/schemathesis/issues/2358)

## [3.33.0](https://github.com/schemathesis/schemathesis/compare/v3.32.2...v3.33.0) - 2024-07-19

### :rocket: Added

-   A set of CLI options and a Python API for including and excluding
    what API operations to test. [#703](https://github.com/schemathesis/schemathesis/issues/703), [#819](https://github.com/schemathesis/schemathesis/issues/819), [#1398](https://github.com/schemathesis/schemathesis/issues/1398)
-   A way to filter API operations by an expression in CLI. [#1006](https://github.com/schemathesis/schemathesis/issues/1006)
-   Support for filtering GraphQL operations by `name`.

### :bug: Fixed

-   Missed `operation_id` & `tag` filter in some cases.
-   Broken compatibility with `Hypothesis<6.108`. [#2357](https://github.com/schemathesis/schemathesis/issues/2357)

### :wastebasket: Deprecated

-   `--method`, `--endpoint`, `--tag`, `--operation-id`,
    `--skip-deprecated-operations` CLI options in favor of the new
    `--include-*` and `--exclude-*` options. See more details in the CLI
    documentation.
-   `method`, `endpoint`, `tag`, `operation_id` and
    `skip_deprecated_operations` arguments in `schemathesis.from_*`
    loaders and the `parametrize` function in favor of the new `include`
    and `exclude` methods on `schema` instances.

## [3.32.2](https://github.com/schemathesis/schemathesis/compare/v3.32.1...v3.32.2) - 2024-07-17

### :bug: Fixed

-   Circular import in `schemathesis.runner.events`.

## [3.32.1](https://github.com/schemathesis/schemathesis/compare/v3.32.0...v3.32.1) - 2024-07-17

### :rocket: Added

-   Filtering by `operation_id` in conditional auth implementation.

### :bug: Fixed

-   Internal error when saving debug logs with
    `--experimental=stateful-test-runner` or
    `--experimental=schema-analysis` enabled. [#2353](https://github.com/schemathesis/schemathesis/issues/2353)

## [3.32.0](https://github.com/schemathesis/schemathesis/compare/v3.31.1...v3.32.0) - 2024-07-14

### :rocket: Added

-   Support for authentication via CLI arguments in new-style stateful
    tests.
-   Support for `--hypothesis-seed` in new-style stateful tests.
-   Support for `--set-*` CLI options in new-style stateful tests.
-   Support for `--max-response-time` in new-style stateful tests.
-   Support for targeted property-based testing in new-style stateful
    tests.
-   Support for `--request-*` CLI options in new-style stateful tests.
-   Support for `--generation-*` CLI options in new-style stateful
    tests.
-   Support for `--max-failures` in new-style stateful tests.
-   Support for `--dry-run` in new-style stateful tests.
-   `all` variant for the `--hypothesis-suppress-health-check` CLI
    option.
-   Support for Hypothesis \>= `6.108.0`.

### :bug: Fixed

-   WSGI support for new-style stateful tests.
-   Ignoring configured data generation methods in new-style stateful
    tests.
-   Using constant `data_generation_method` value for HTTP interactions
    in VCR cassettes.
-   Not reporting errors with `--experimental=stateful-only`. [#2326](https://github.com/schemathesis/schemathesis/issues/2326)
-   Internal error on CTRL-C during new-style stateful tests.
-   Use `--request-proxy` for API probing.
-   Fill the `seed` field in cassettes for new-style stateful tests.
-   Ignoring remote scope when getting API operation by reference.

### :wrench: Changed

-   Do not run new-style stateful tests if unit tests exited due to
    `--exitfirst`.
-   Display error details if API probing fails.

## [3.31.1](https://github.com/schemathesis/schemathesis/compare/v3.31.0...v3.31.1) - 2024-07-03

### :bug: Fixed

-   Generating negative test cases for path and query parameters. [#2312](https://github.com/schemathesis/schemathesis/issues/2312)

### :wrench: Changed

-   Do not consider ignoring additional parameters as a failure in
    `negative_data_rejection`.

## [3.31.0](https://github.com/schemathesis/schemathesis/compare/v3.30.4...v3.31.0) - 2024-06-30

### :rocket: Added

-   Storing cassettes in the HAR format via the `--cassette-format=har`
    CLI option. [#2299](https://github.com/schemathesis/schemathesis/issues/2299)
-   Support for cassettes in the new-style stateful test runner.
-   `--generation-with-security-parameters=false` CLI option to disable
    generation of security parameters (like tokens) in test cases.

### :bug: Fixed

-   Incorrect test case ids stored in VCR cassettes. [#2302](https://github.com/schemathesis/schemathesis/issues/2302)
-   Incorrect reference resolution scope for security schemes if the API
    operation has a different scope than the global security schemes. [#2300](https://github.com/schemathesis/schemathesis/issues/2300)
-   Properly display unresolvable reference if it comes from a missing
    file.

## [3.30.4](https://github.com/schemathesis/schemathesis/compare/v3.30.3...v3.30.4) - 2024-06-28

### :bug: Fixed

-   Missing overrides from `--set-*` CLI options in tests for explicit
    examples.

## [3.30.3](https://github.com/schemathesis/schemathesis/compare/v3.30.2...v3.30.3) - 2024-06-27

### :bug: Fixed

-   Internal error when piping stdout to a file in CLI on Windows.

## [3.30.2](https://github.com/schemathesis/schemathesis/compare/v3.30.1...v3.30.2) - 2024-06-27

### :bug: Fixed

-   Excessive `urllib3` warnings during testing `localhost` via `https`.
-   Misreporting of undocumented `Content-Type` when documented content
    types contain wildcards.
-   Incorrect test case reporting when code samples contain a single
    sanitized parameter. [#2294](https://github.com/schemathesis/schemathesis/issues/2294)

## [3.30.1](https://github.com/schemathesis/schemathesis/compare/v3.30.0...v3.30.1) - 2024-06-24

### :rocket: Added

-   `--output-truncate=false` CLI option to disable schema and response
    payload truncation in error messages.

### :wrench: Changed

-   More fine-grained events for stateful testing.

### :bug: Fixed

-   Internal error caused by an upstream race condition bug in
    Hypothesis. [#2269](https://github.com/schemathesis/schemathesis/issues/2269)
-   Do not output stateful tests sub-section in CLI if there are no
    stateful tests due to applied filters.

## [3.30.0](https://github.com/schemathesis/schemathesis/compare/v3.29.2...v3.30.0) - 2024-06-23

### :rocket: Added

-   **EXPERIMENTAL**: New stateful test runner in CLI. [#864](https://github.com/schemathesis/schemathesis/issues/864)
-   The `--experimental=stateful-only` CLI flag to run only stateful
    tests if the new test runner is enabled. Note that this feature is
    experimental and may change in future releases without notice.
-   Ability to extract values from headers, path, and query parameters
    using regular expressions in OpenAPI links.
-   The `negative_data_rejection` check. It ensures that the API rejects
    negative data as specified in the schema.
-   The `use_after_free` check. It ensures that the API returns a 404
    response after a successful DELETE operation on an object. At the
    moment, it is only available in state-machine-based stateful
    testing.
-   Support for building dynamic payloads via OpenAPI links. This allows
    for building objects or arrays where nested items are not hardcoded
    but dynamically evaluated.
-   `APIStateMachine.format_rules` method to format transition rules in
    a human-readable format.

```
POST /user
└── 201
    ├── GET /users/{ids}
    └── DELETE /user/{id}

GET /users/{ids}
└── 200
    └── PATCH /user

DELETE /user/{id}
└── 204
    └── DELETE /user/{id}
```

### :wrench: Changed

-   Enforce the `minLength` keyword on string path parameters to avoid
    the rejection of empty values later on. This improves the
    performance of data generation.
-   Rework building state machines for stateful testing to improve
    performance.
-   Improve error messages on `MaxRetryError`. [#2234](https://github.com/schemathesis/schemathesis/issues/2234)
-   Migrate to new-style `pytest` hooks. [#2181](https://github.com/schemathesis/schemathesis/issues/2181)
-   Filter out Hypothesis' warning about resetting the recursion limit
    in multi-worker tests.
-   Show sub-schema location in `response_schema_conformance` failure
    messages. [#2270](https://github.com/schemathesis/schemathesis/issues/2270)
-   Avoid collecting data for stateful tests in CLI when they are
    explicitly disabled.

### :bug: Fixed

-   Internal error during OpenAPI link resolution if the needed
    parameter is missing in the response.
-   Improper output when a JSON pointer can't be resolved during OpenAPI
    link resolution.
-   Generating invalid examples created by wrapping a named example
    value into another object. [#2238](https://github.com/schemathesis/schemathesis/issues/2238)
-   Distinguish more failures in stateful testing.
-   Generate different functions for state machine transitions to
    properly use swarm testing.
-   `RuntimeError` caused by a race condition when initializing
    Hypothesis' PRNG in multiple workers.
-   Missing body in `Case` if it is mutated after the `make_case` call. [#2208](https://github.com/schemathesis/schemathesis/issues/2208)
-   Internal error when a rate limiter hits its limit. [#2254](https://github.com/schemathesis/schemathesis/issues/2254)
-   Internal error during reference resolving when using relative file
    paths.
-   Ignoring property examples defined under the `example` key in Open
    API 2.0 schemas. [#2277](https://github.com/schemathesis/schemathesis/issues/2277)

### :fire: Removed

-   Support for `pytest<6.0`.

### :racing_car: Performance

-   Improve performance of copying schemas.

## [3.29.2](https://github.com/schemathesis/schemathesis/compare/v3.29.1...v3.29.2) - 2024-05-31

### :bug: Fixed

-   Remove temporary `print` calls.

## [3.29.1](https://github.com/schemathesis/schemathesis/compare/v3.29.0...v3.29.1) - 2024-05-31

### :bug: Fixed

-   Inlining too much in stateful testing.

## [3.29.0](https://github.com/schemathesis/schemathesis/compare/v3.28.1...v3.29.0) - 2024-05-30

**Changed**:

-   **INTERNAL**: Remove the ability to mutate components used in
    `schema["/path"]["METHOD"]` access patterns.

### :bug: Fixed

-   Not serializing shared parameters for an API operation.
-   `OperationNotFound` raised in `schema.get_operation_by_id` if the
    relevant path item is behind a reference.
-   Missing parameters shared under the same path in stateful testing if
    the path is behind a reference.
-   `KeyError` instead of `OperationNotFound` when the operation ID is
    not found in Open API 3.1 without path entries.
-   Not respecting `allow_x00=False` in headers and cookies. [#2220](https://github.com/schemathesis/schemathesis/issues/2220)
-   Internal error when building an error message for some
    network-related issues. [#2219](https://github.com/schemathesis/schemathesis/issues/2219)

### :racing_car: Performance

-   Optimize `schema["/path"]["METHOD"]` access patterns and reduce
    memory usage.
-   Optimize `get_operation_by_id` method performance and reduce memory
    usage.
-   Optimize `get_operation_by_reference` method performance.
-   Less copying during schema traversal.

## [3.28.1](https://github.com/schemathesis/schemathesis/compare/v3.28.0...v3.28.1) - 2024-05-11

### :bug: Fixed

-   Internal error on unresolvable Open API links during stateful
    testing.
-   Internal error when media type definition has only `example` or
    `examples` keys.

### :racing_car: Performance

-   Improve performance of `add_link` by avoiding unnecessary reference
    resolving.

## [3.28.0](https://github.com/schemathesis/schemathesis/compare/v3.27.1...v3.28.0) - 2024-05-10

### :rocket: Added

-   `Request.deserialize_body` and `Response.deserialize_body` helper
    methods to deserialize payloads to bytes from Base 64.
-   Support for `multipart/mixed` media type.

### :wrench: Changed

-   Do not show suggestion to show a traceback on Hypothesis'
    `Unsatisfiable` error.
-   Clarify error message on unsupported recursive references.
-   Report more details on some internal errors instead of "Unknown
    Schema Error".
-   Update error message on why Schemathesis can't generate test cases
    for some API operations.

### :bug: Fixed

-   Internal error on Windows when the CLI output is redirected to a
    file and code samples contain non CP1252 characters.
-   Properly check for nested recursive references inside combinators.
    This makes Schemathesis work with more schemas with recursive
    references.

## [3.27.1](https://github.com/schemathesis/schemathesis/compare/v3.27.0...v3.27.1) - 2024-04-29

### :rocket: Added

-   `GenerationConfig.headers.strategy` attribute for customizing header
    generation. [#2137](https://github.com/schemathesis/schemathesis/issues/2137)
-   Support for `python -m schemathesis.cli`. [#2142](https://github.com/schemathesis/schemathesis/issues/2142)
-   Support for `anyio>=4.0`. [#2081](https://github.com/schemathesis/schemathesis/issues/2081)

### :bug: Fixed

-   Supporting non-Starlette ASGI apps. [#2136](https://github.com/schemathesis/schemathesis/issues/2136)
-   Missing version metadata in ASGI client causing errors with
    ASGI3-only apps. [#2136](https://github.com/schemathesis/schemathesis/issues/2136)

## [3.27.0](https://github.com/schemathesis/schemathesis/compare/v3.26.2...v3.27.0) - 2024-04-14

### :rocket: Added

-   `Case.as_transport_kwargs` method to simplify the creation of
    transport-specific keyword arguments for sending requests.

### :wrench: Changed

-   Make `Case.call` work with `ASGI` & `WSGI` applications.
-   Extend the JUnit XML report format to match CLI output including
    skipped tests, code samples, and more.

### :wastebasket: Deprecated

-   `Case.call_wsgi` & `Case.call_asgi` in favor of `Case.call`.
-   `Case.as_requests_kwargs` & `Case.as_werkzeug_kwargs` in favor of
    `Case.as_transport_kwargs`.

## [3.26.2](https://github.com/schemathesis/schemathesis/compare/v3.26.1...v3.26.2) - 2024-04-06

### :rocket: Added

-   Support for `pyrate-limiter>=3.0`.

### :bug: Fixed

-   Excluding `\x00` bytes as a result of probes.

## [3.26.1](https://github.com/schemathesis/schemathesis/compare/v3.26.0...v3.26.1) - 2024-04-04

### :rocket: Added

-   Store time needed to generate each test case.

### :bug: Fixed

-   `InvalidArgument` when using `from_pytest_fixture` with parametrized
    pytest fixtures and Hypothesis settings. [#2115](https://github.com/schemathesis/schemathesis/issues/2115)

## [3.26.0](https://github.com/schemathesis/schemathesis/compare/v3.25.6...v3.26.0) - 2024-03-21

### :rocket: Added

-   Support for per-media type data generators. [#962](https://github.com/schemathesis/schemathesis/issues/962)
-   Support for `application/yaml` & `text/yml` media types in
    `YAMLSerializer`.
-   **EXPERIMENTAL**: Run automatic schema optimization & format
    inference if CLI is authenticated in Schemathesis.io.

### :bug: Fixed

-   Not resolving references in nested security schemes. [#2073](https://github.com/schemathesis/schemathesis/issues/2073)

### :wrench: Changed

-   Improve error message when the minimum possible example is too
    large.

## [3.25.6](https://github.com/schemathesis/schemathesis/compare/v3.25.5...v3.25.6) - 2024-03-02

### :bug: Fixed

-   Not respecting `allow_x00` and `codec` configs options during
    filling gaps in explicit examples.
-   Internal error when sending `multipart/form-data` requests when the
    schema defines the `*/*` content type.
-   Internal error when YAML payload definition contains nested `binary`
    format.
-   Internal error when an Open API 2.0 schema contains no `swagger` key
    and the schema version is forced.

### :wrench: Changed

-   Indicate API probing results in CLI.

## [3.25.5](https://github.com/schemathesis/schemathesis/compare/v3.25.4...v3.25.5) - 2024-02-29

### :bug: Fixed

-   Incorrect error message when the code inside the hook module raises
    `ImportError`. [#2074](https://github.com/schemathesis/schemathesis/issues/2074)
-   Compatibility with Hypothesis \>6.98.14
-   Not respecting `allow_x00` and `codec` configs options for data
    generation in some cases. [#2072](https://github.com/schemathesis/schemathesis/issues/2072)

## [3.25.4](https://github.com/schemathesis/schemathesis/compare/v3.25.3...v3.25.4) - 2024-02-25

### :wrench: Changed

-   Improve error message when the minimum possible example is too
    large.

## [3.25.3](https://github.com/schemathesis/schemathesis/compare/v3.25.2...v3.25.3) - 2024-02-22

### :rocket: Added

-   Added `__contains__` method to `ParameterSet` for easier parameter
    checks in hooks.

### :wrench: Changed

-   Suppress TLS-related warnings during API probing.

## [3.25.2](https://github.com/schemathesis/schemathesis/compare/v3.25.1...v3.25.2) - 2024-02-21

### :rocket: Added

-   Run automatic probes to detect the application capabilities before
    testing. They allow for more accurate data generation, reducing
    false positive test failures. [#1840](https://github.com/schemathesis/schemathesis/issues/1840)
-   Support running async Python tests with `trio`. [#1872](https://github.com/schemathesis/schemathesis/issues/1872)

### :bug: Fixed

-   Invalid spec detection if the experimental support for Open API 3.1
    is not explicit explicitly enabled.
-   Invalid spec detection if the input YAML contains not allowed
    characters.
-   `AttributeError` when using the experimental support for Open API
    3.1 with multiple workers.
-   Do not skip API operation if it is still possible to generate
    positive tests when `-D all` is passed.

## [3.25.1](https://github.com/schemathesis/schemathesis/compare/v3.25.0...v3.25.1) - 2024-02-10

### :wrench: Changed

-   **CLI**: Enhanced Open API 3.1.0 support messaging, now suggesting
    `--experimental=openapi-3.1` option for partial compatibility.

### :bug: Fixed

-   Not reporting errors during testing of explicit examples when data
    generation is flaky.

## [3.25.0](https://github.com/schemathesis/schemathesis/compare/v3.24.3...v3.25.0) - 2024-02-07

### :rocket: Added

-   `--hypothesis-no-phases` CLI option to disable Hypothesis testing
    phases. [#1324](https://github.com/schemathesis/schemathesis/issues/1324)
-   Support for loading GraphQL schemas from JSON files that contain the
    `__schema` key.
-   Response validation for GraphQL APIs.
-   Support `tag` in filters for custom auth.
-   Support for testing examples inside `anyOf` / `oneOf` / `allOf`
    keywords.
-   Support for the `text/xml` media type in `XMLSerializer`.
-   Support for the `text/json` media type in `JSONSerializer`.
-   Support for pytest 8.

### :wrench: Changed

-   **CLI**: Eagerly check for permissions when writing output to a
    file, including JUnit XML and other reports.
-   **Python**: Explicitly note that combining `@schema.given` with
    explicit examples from the spec is not supported. [#1217](https://github.com/schemathesis/schemathesis/issues/1217)
-   Clarify error message when a state machine has no transitions. [#1992](https://github.com/schemathesis/schemathesis/issues/1992)
-   Do not consider missing the `paths` key an error for Open API 3.1.
-   Improved formatting of multiple errors within the same API operation.
-   Allow arbitrary objects in array for `application/x-www-form-urlencoded` payloads.

### :wastebasket: Deprecated

-   The `--contrib-unique-data` CLI option and the corresponding
    `schemathesis.contrib.unique_data` hook. The concept of this feature
    does not fit the core principles of Hypothesis where strategies are
    configurable on a per-example basis but this feature implies
    uniqueness across examples. This leads to cryptic error messages
    about external state and flaky test runs, therefore it will be
    removed in Schemathesis 4.0

### :bug: Fixed

-   **CLI**: Do not duplicate the error message in the output when the
    error has no traceback and the `--show-trace` option is provided.
-   **Open API**: Internal error on path templates that contain `.`
    inside path parameters.
-   **Open API**: YAML serialization of data generated for schemas with
    `format: binary`.
-   Create parent directories when saving JUnit XML reports and other
    file-based output. [#1995](https://github.com/schemathesis/schemathesis/issues/1995)
-   Internal error when an API operation contains multiple parameters
    with the same name and some of them contain the `examples` keyword.
-   Internal error during query parameter generation on schemas that do
    not contain the `type` keyword.
-   Example generation for request body parameters using `$ref`.
-   Generating examples for properties that have deeply nested `$ref`.
-   Generating examples for properties with boolean sub-schemas.
-   Validating responses with boolean sub-schemas on Open API 3.1.
-   `TypeError` on non-string `pattern` values. This could happen on
    values in YAML, such that when not quoted, they are parsed as
    non-strings.
-   Testing examples requiring unsupported payload media types resulted
    in an internal error. These are now correctly reported as errors
-   Internal error on unsupported regular expressions in inside
    properties during example generation.
-   Missing XML definitions when the media type contains options like
    `application/xml; charset=utf-8`.
-   Unhandled timeout while reading the response payload.
-   Internal error when the header example in the schema is not a valid
    header.
-   Handle `KeyError` during state machine creation.
-   Deduplicate network errors that contain unique URLs in their
    messages.
-   Not reporting multiple errors of different kinds at the same API
    operation.
-   Group similar errors within the same API operation.

## [3.24.3](https://github.com/schemathesis/schemathesis/compare/v3.24.2...v3.24.3) - 2024-01-23

### :bug: Fixed

-   Incorrect base URL handling for GraphQL schemas. [#1987](https://github.com/schemathesis/schemathesis/issues/1987)

## [3.24.2](https://github.com/schemathesis/schemathesis/compare/v3.24.1...v3.24.2) - 2024-01-23

### :rocket: Added

-   **Python**: Shortcut to create strategies for all operations or a
    subset of them via `schema.as_strategy()` and
    `schema["/path/"].as_strategy()`. [#1982](https://github.com/schemathesis/schemathesis/issues/1982)

### :wrench: Changed

-   **Python**: Cleaner `repr` for GraphQL & Open API schemas.
-   **GraphQL**: Show suggestion when a field is not found in
    `schema["Query"][field_name]`.

### :bug: Fixed

-   Filter out test cases that can not be serialized when the API
    operation requires `application/x-www-form-urlencoded`. [#1306](https://github.com/schemathesis/schemathesis/issues/1306)

## [3.24.1](https://github.com/schemathesis/schemathesis/compare/v3.24.0...v3.24.1) - 2024-01-22

### :wrench: Changed

-   Cleanup SSL error messages.

### :bug: Fixed

-   Internal error when an unresolvable pointer occurs during data
    generation.
-   Internal errors when references lead to non-objects.
-   Missing `schema.override` on schemas created via the
    `from_pytest_fixture` loader.
-   Not calling hooks for `query` / `cookies` / `headers` in GraphQL
    schemas. [#1978](https://github.com/schemathesis/schemathesis/issues/1978)
-   Inability to access individual operations in GraphQL schema objects. [#1976](https://github.com/schemathesis/schemathesis/issues/1976)

## [3.24.0](https://github.com/schemathesis/schemathesis/compare/v3.23.1...v3.24.0) - 2024-01-21

### :rocket: Added

-   CLI options for overriding Open API parameters in test cases. [#1676](https://github.com/schemathesis/schemathesis/issues/1676)
-   A way to override Open API parameters the `pytest` integration with
    the `override` decorator. [#8](https://github.com/schemathesis/schemathesis/issues/8)
-   **Open API**: Support for the `examples` keyword inside individual
    property schemas. [#1730](https://github.com/schemathesis/schemathesis/issues/1730), [#1320](https://github.com/schemathesis/schemathesis/issues/1320)
-   **Open API**: Extract explicit examples from all defined media
    types. [#921](https://github.com/schemathesis/schemathesis/issues/921)

### :wrench: Changed

-   Raise an error if it is not possible to generate explicit examples. [#1771](https://github.com/schemathesis/schemathesis/issues/1771)
-   Avoid using the deprecated `cgi` module. [#1962](https://github.com/schemathesis/schemathesis/issues/1962)

### :bug: Fixed

-   **Open API**: Properly combine multiple explicit examples extracted
    from `examples` and `example` fields. [#1360](https://github.com/schemathesis/schemathesis/issues/1360)
-   **Open API**: Ignoring examples referenced via the `$ref` keyword. [#1692](https://github.com/schemathesis/schemathesis/issues/1692)

## [3.23.1](https://github.com/schemathesis/schemathesis/compare/v3.23.0...v3.23.1) - 2024-01-14

### :wrench: Changed

-   Do not auto-detect spec if the `--force-schema-version` CLI option
    is present.
-   Do not assume GraphQL when trying to auto-detect spec in an empty
    input file.

### :bug: Fixed

-   Internal error when the schema file is empty.

## [3.23.0](https://github.com/schemathesis/schemathesis/compare/v3.22.1...v3.23.0) - 2023-12-29

### :rocket: Added

-   New CLI option `--contrib-openapi-fill-missing-examples` to
    automatically generate random examples for API operations that lack
    explicit examples. [#1728](https://github.com/schemathesis/schemathesis/issues/1728), [#1376](https://github.com/schemathesis/schemathesis/issues/1376)
-   New CLI option `--request-proxy` to set HTTP(s) proxies for network
    calls. [#1723](https://github.com/schemathesis/schemathesis/issues/1723)

### :wrench: Changed

-   Validate `--generation-codec` values in CLI.
-   Do not deepcopy responses before passing to checks. They are not
    supposed to be mutated inside checks.
-   Pin `anyio` to `<4` due to incompatibility with
    `starlette-testclient`.

### :bug: Fixed

-   Internal error when the configured proxy is not available.
-   Not using `examples` from shared `parameters`. [#1729](https://github.com/schemathesis/schemathesis/issues/1729), [#1513](https://github.com/schemathesis/schemathesis/issues/1513)

## [3.22.1](https://github.com/schemathesis/schemathesis/compare/v3.22.0...v3.22.1) - 2023-12-04

### :bug: Fixed

-   Internal error during network error handling. [#1933](https://github.com/schemathesis/schemathesis/issues/1933)

## [3.22.0](https://github.com/schemathesis/schemathesis/compare/v3.21.2...v3.22.0) - 2023-12-03

### :rocket: Added

-   Support for `hypothesis-jsonschema==0.23`.
-   A way to control what characters are used for string generation. [#1142](https://github.com/schemathesis/schemathesis/issues/1142), [#1286](https://github.com/schemathesis/schemathesis/issues/1286), [#1562](https://github.com/schemathesis/schemathesis/issues/1562), [#1668](https://github.com/schemathesis/schemathesis/issues/1668)
-   Display the total number of collected links in the CLI output. [#1383](https://github.com/schemathesis/schemathesis/issues/1383)
-   `arm64` Docker builds. [#1740](https://github.com/schemathesis/schemathesis/issues/1740).
-   Use Python 3.12 in Docker images.
-   Store Docker image name in `Metadata`.
-   GraphQL scalar strategies for `Date`, `Time`, `DateTime`, `IP`,
    `IPv4`, `IPv6`, `Long`, `BigInt` and `UUID`. [#1690](https://github.com/schemathesis/schemathesis/issues/1690)

### :wrench: Changed

-   Bump the minimum supported Hypothesis version to `6.84.3`.
-   Bump the minimum supported `jsonschema` version to `4.18.0`.
-   Bump the minimum supported `hypothesis_graphql` version to `0.11.0`.
-   Use the same random seed for all tests in CLI. [#1384](https://github.com/schemathesis/schemathesis/issues/1384).
-   Improve serialization error messages in CLI.
-   Store skip reason in the runner events.
-   Build `bookworm`-based Debian Docker images instead of
    `buster`-based.
-   Improve error message on unknown scalar types in GraphQL.
-   Better auto-detection of GraphQL schemas.
-   Display parsing errors for schemas that are expected to be JSON or
    YAML.

### :wastebasket: Deprecated

-   Using the `--show-errors-tracebacks` CLI option. Use `--show-trace`
    instead.

### :bug: Fixed

-   Internal error when a non-existing schema file is passed together
    with `--base-url`. [#1912](https://github.com/schemathesis/schemathesis/issues/1912).
-   Internal error during schema loading from invalid URLs.
-   Ignore incompatible GraphQL checks in CLI rather than fail the whole
    test run. [#1918](https://github.com/schemathesis/schemathesis/issues/1918).

### :fire: Removed

-   Support for Python 3.7.
-   Unnecessary dependencies on `typing-extensions` and
    `importlib-metadata`.

## [3.21.2](https://github.com/schemathesis/schemathesis/compare/v3.21.1...v3.21.2) - 2023-11-27

### :rocket: Added

-   Support for `hypothesis>=6.90.1`.

## [3.21.1](https://github.com/schemathesis/schemathesis/compare/v3.21.0...v3.21.1) - 2023-11-16

### :rocket: Added

-   Basic support for `httpx` in `Case.validate_response`.

### :wrench: Changed

-   Restore the ability to import `NOT_SET` from `schemathesis.utils`. [#1890](https://github.com/schemathesis/schemathesis/issues/1890)

## [3.21.0](https://github.com/schemathesis/schemathesis/compare/v3.20.2...v3.21.0) - 2023-11-09

### :rocket: Added

-   Add Python 3.12 compatibility. [#1809](https://github.com/schemathesis/schemathesis/issues/1809)
-   Separate command for report upload.

### :wrench: Changed

-   Generated binary data inside `Case.body` is wrapped with a custom
    wrapper - `Binary` in order to simplify compatibility with
    `hypothesis-jsonschema`.
-   Do not modify `Case.body` inside `Case.as_requests_kwargs` when
    serializing multipart data.
-   **INTERNAL**: Moved heavy imports inside functions to improve CLI
    startup time by 4.3x, not affecting overall execution speed. [#1509](https://github.com/schemathesis/schemathesis/issues/1509)
-   Improved messaging for loading hooks and WSGI application issues.
-   Refined documentation strings for CLI options.
-   Added an error message if an internal error happened inside CLI
    event handler.
-   Unified CLI messages for errors arising from network, configuration,
    and Hypothesis-related issues. [#1600](https://github.com/schemathesis/schemathesis/issues/1600), [#1607](https://github.com/schemathesis/schemathesis/issues/1607), [#1782](https://github.com/schemathesis/schemathesis/issues/1782), [#1835](https://github.com/schemathesis/schemathesis/issues/1835)
-   Try to validate JSON data even if there is no proper `Content-Type`
    header. [#1787](https://github.com/schemathesis/schemathesis/issues/1787)
-   Refined failure reporting for clarity. [#1784](https://github.com/schemathesis/schemathesis/issues/1784), [#1785](https://github.com/schemathesis/schemathesis/issues/1785), [#1790](https://github.com/schemathesis/schemathesis/issues/1790), [#1799](https://github.com/schemathesis/schemathesis/issues/1799), [#1800](https://github.com/schemathesis/schemathesis/issues/1800)

## [3.20.2](https://github.com/schemathesis/schemathesis/compare/v3.20.1...v3.20.2) - 2023-10-27

### :bug: Fixed

-   Incorrect documentation & implementation for enabling experimental
    features in `pytest`.

## [3.20.1](https://github.com/schemathesis/schemathesis/compare/v3.20.0...v3.20.1) - 2023-10-20

### :wrench: Changed

-   Improved CLI error messages for missing or invalid arguments.

## [3.20.0](https://github.com/schemathesis/schemathesis/compare/v3.19.7...v3.20.0) - 2023-10-18

### :rocket: Added

-   Support for `application/xml` serialization based on Open API schema
    definitions. [#733](https://github.com/schemathesis/schemathesis/issues/733)
-   Hook shortcuts (`filter_query`, `map_header`, etc.) to minimize
    boilerplate in extensions. [#1673](https://github.com/schemathesis/schemathesis/issues/1673)
-   Support for colored output from docker container. [#1170](https://github.com/schemathesis/schemathesis/issues/1170)
-   A way to disable suggestion for visualizing test results via the
    `SCHEMATHESIS_REPORT_SUGGESTION=0` environment variable. [#1802](https://github.com/schemathesis/schemathesis/issues/1802)
-   Automatic FastAPI fixup injecting for ASGI loaders, eliminating the
    need for manual setup. [#1797](https://github.com/schemathesis/schemathesis/issues/1797)
-   Support for `body` hooks in GraphQL schemas, enabling custom
    filtering or modification of queries and mutations. [#1464](https://github.com/schemathesis/schemathesis/issues/1464)
-   New `filter_operations` hook to conditionally include or exclude
    specific API operations from being tested.
-   Added `contains` method to `ParameterSet` for easier parameter
    checks in hooks. [#1789](https://github.com/schemathesis/schemathesis/issues/1789)
-   Automatic sanitization of sensitive data in the output is now
    enabled by default. This feature can be disabled using the
    `--sanitize-output=false` CLI option. For more advanced
    customization, use `schemathesis.sanitizing.configure()`. [#1794](https://github.com/schemathesis/schemathesis/issues/1794)
-   `--experimental=openapi-3.1` CLI option for experimental support of
    OpenAPI 3.1. This enables compatible JSON Schema validation for
    responses, while data generation remains OpenAPI 3.0-compatible. [#1820](https://github.com/schemathesis/schemathesis/issues/1820)

**Note**: Experimental features can change or be removed in any minor
version release.

### :wrench: Changed

-   Support `Werkzeug>=3.0`. [#1819](https://github.com/schemathesis/schemathesis/issues/1819)
-   Refined generated reproduction code and shortened
    `X-Schemathesis-TestCaseId` for easier debugging. [#1801](https://github.com/schemathesis/schemathesis/issues/1801)
-   Add `case` as the first argument to `AuthContext.set`. Previous
    calling convention is still supported. [#1788](https://github.com/schemathesis/schemathesis/issues/1788)
-   Disable the 'explain' phase in Hypothesis to improve performance. [#1808](https://github.com/schemathesis/schemathesis/issues/1808)
-   Simplify Python code samples for failure reproduction.
-   Do not display `InsecureRequestWarning` in CLI output if the user
    explicitly provided `--request-tls-verify=false`. [#1780](https://github.com/schemathesis/schemathesis/issues/1780)
-   Enhance CLI output for schema loading and internal errors, providing
    clearer diagnostics and guidance. [#1781](https://github.com/schemathesis/schemathesis/issues/1781), [#1517](https://github.com/schemathesis/schemathesis/issues/1517), [#1472](https://github.com/schemathesis/schemathesis/issues/1472)

Before:

``` text
Failed to load schema from https://127.0.0.1:6423/openapi.json
You can use `--wait-for-schema=NUM` to wait for a maximum of NUM seconds on the API schema availability.

Error: requests.exceptions.SSLError: HTTPSConnectionPool(host='localhost', port=6423): Max retries exceeded with url: /openapi.json (Caused by SSLError(SSLCertVerificationError(1, '[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:992)')))

Add this option to your command line parameters to see full tracebacks: --show-errors-tracebacks
```

After:

``` text
Schema Loading Error

SSL verification problem

    [SSL: WRONG_VERSION_NUMBER] wrong version number

Tip: Bypass SSL verification with `--request-tls-verify=false`.
```

### :wastebasket: Deprecated

-   Defining `AuthProvider.get` with a single `context` argument. The
    support will be removed in Schemathesis `4.0`.

### :bug: Fixed

-   Fixed type hint for `AuthProvider`. [#1776](https://github.com/schemathesis/schemathesis/issues/1776)
-   Do not skip negative tests if the generated value is `None`.
-   Lack of execution for ASGI events during testing. [#1305](https://github.com/schemathesis/schemathesis/issues/1305), [#1727](https://github.com/schemathesis/schemathesis/issues/1727)
-   Confusing error message when trying to load schema from a
    non-existing file. [#1602](https://github.com/schemathesis/schemathesis/issues/1602)
-   Reflect disabled TLS verification in generated code samples. [#1054](https://github.com/schemathesis/schemathesis/issues/1054)
-   Generated cURL commands now include the `Content-Type` header, which
    was previously omitted. [#1783](https://github.com/schemathesis/schemathesis/issues/1783)
-   Improperly serialized headers in
    `SerializedHistoryEntry.case.extra_headers`.

### :racing_car: Performance

-   Optimize event data emission by postponing code sample generation,
    resulting in a `~4%` reduction in the emitted events data size.

### :fire: Removed

-   Unused `SerializedError.example` attribute. It used to be populated
    for flaky errors before they became regular failures.
-   Unused `TestResult.overridden_headers` attribute.

## [3.19.7](https://github.com/schemathesis/schemathesis/compare/v3.19.6...v3.19.7) - 2023-09-03

### :bug: Fixed

-   `Unsatisfiable` error for multiple security schemes applied to the
    same API operation and an explicit `Authorization` header. [#1763](https://github.com/schemathesis/schemathesis/issues/1763)

## [3.19.6](https://github.com/schemathesis/schemathesis/compare/v3.19.5...v3.19.6) - 2023-08-14

### :bug: Fixed

-   Broken `--report` CLI argument under `click>=8.1.4`. [#1753](https://github.com/schemathesis/schemathesis/issues/1753)

## [3.19.5](https://github.com/schemathesis/schemathesis/compare/v3.19.4...v3.19.5) - 2023-06-03

### :bug: Fixed

-   Do not raise `Unsatisfiable` when explicit headers are provided for
    negative tests.
-   Do not raise `Unsatisfiable` when no headers can be negated.

## [3.19.4](https://github.com/schemathesis/schemathesis/compare/v3.19.3...v3.19.4) - 2023-06-03

### :bug: Fixed

-   Improved handling of negative test scenarios by not raising
    `Unsatisfiable` when path parameters cannot be negated but other
    parameters can be negated.

## [3.19.3](https://github.com/schemathesis/schemathesis/compare/v3.19.2...v3.19.3) - 2023-05-25

### :wrench: Changed

-   Support `requests<3`. [#1742](https://github.com/schemathesis/schemathesis/issues/1742)
-   Bump the minimum supported `Hypothesis` version to `6.31.6` to
    reflect requirement from `hypothesis-jsonschema`.

### :bug: Fixed

-   `HypothesisDeprecationWarning` regarding deprecated
    `HealthCheck.all()`. [#1739](https://github.com/schemathesis/schemathesis/issues/1739)

## [3.19.2](https://github.com/schemathesis/schemathesis/compare/v3.19.1...v3.19.2) - 2023-05-20

### :rocket: Added

-   You can now provide a tuple of checks to exclude when validating a
    response.

## [3.19.1](https://github.com/schemathesis/schemathesis/compare/v3.19.0...v3.19.1) - 2023-04-26

### :wrench: Changed

-   Support `requests<2.29`.

### :bug: Fixed

-   Passing `params` / `cookies` to `case.call` causing `TypeError`. [#1734](https://github.com/schemathesis/schemathesis/issues/1734)

### :fire: Removed

-   Direct dependency on `attrs`.

## [3.19.0](https://github.com/schemathesis/schemathesis/compare/v3.18.5...v3.19.0) - 2023-03-22

### :rocket: Added

-   Schemathesis now supports custom authentication mechanisms from the
    `requests` library. You can use
    `schemathesis.auth.set_from_requests` to set up Schemathesis CLI
    with any third-party authentication implementation that works with
    `requests`. [#1700](https://github.com/schemathesis/schemathesis/issues/1700)

``` python
import schemathesis
from requests_ntlm import HttpNtlmAuth

schemathesis.auth.set_from_requests(HttpNtlmAuth("domain\\username", "password"))
```

-   Ability to apply authentication conditionally to specific API
    operations using a combination of `@schemathesis.auth.apply_to()`
    and `@schemathesis.auth.skip_for()` decorators.

``` python
import schemathesis


# Apply auth only for operations that path starts with `/users/` but not the `POST` method
@schemathesis.auth().apply_to(path_regex="^/users/").skip_for(method="POST")
class MyAuth: ...
```

-   Add a convenience mapping-like interface to `OperationDefinition`
    including indexing access, the `get` method, and "in" support.
-   Request throttling via the `--rate-limit` CLI option. [#910](https://github.com/schemathesis/schemathesis/issues/910)

### :wrench: Changed

-   Unified Schemathesis custom authentication usage via the
    `schema.auth` decorator, replacing the previous
    `schema.auth.register` and `schema.auth.apply` methods:

``` python
import schemathesis

schema = schemathesis.from_uri("https://example.schemathesis.io/openapi.json")


# Schema-level auth
# Before: @schema.auth.register()
@schema.auth()
class MyAuth: ...


# Test-level auth
# Before: @schema.auth.apply(MyAuth)
@schema.auth(MyAuth)
@schema.parametrize()
def test_api(case): ...
```

### :bug: Fixed

-   Handling of query parameters and cookies passed to `case.call` and
    query parameters passed to `case.call_wsgi`. The user-provided
    values are now merged with the data generated by Schemathesis,
    instead of overriding it completely. [#1705](https://github.com/schemathesis/schemathesis/issues/1705)
-   Parameter definition takes precedence over security schemes with the
    same name.
-   `Unsatisfiable` error when explicit header name passed via CLI
    clashes with the header parameter name. [#1699](https://github.com/schemathesis/schemathesis/issues/1699)
-   Not using the `port` keyword argument in schema loaders during API
    schema loading. [#1721](https://github.com/schemathesis/schemathesis/issues/1721)

## [3.18.5](https://github.com/schemathesis/schemathesis/compare/v3.18.4...v3.18.5) - 2023-02-18

### :rocket: Added

-   Support for specifying the path to load hooks from via the
    `SCHEMATHESIS_HOOKS` environment variable.
    `[#1702](https://github.com/schemathesis/schemathesis/issues/1702)`.

### :wastebasket: Deprecated

-   Use of the `--pre-run` CLI option for loading hooks. Use the
    `SCHEMATHESIS_HOOKS` environment variable instead.

## [3.18.4](https://github.com/schemathesis/schemathesis/compare/v3.18.3...v3.18.4) - 2023-02-16

### :wrench: Changed

-   Support any Werkzeug 2.x in order to allow mitigation of
    [CVE-2023-25577](https://github.com/advisories/GHSA-xg9f-g7g7-2323). [#1695](https://github.com/schemathesis/schemathesis/issues/1695)

## [3.18.3](https://github.com/schemathesis/schemathesis/compare/v3.18.2...v3.18.3) - 2023-02-12

### :rocket: Added

-   `APIStateMachine.run` method to simplify running stateful tests.

### :wrench: Changed

-   Improved quality of generated test sequences by updating state
    machines in Schemathesis to always run a minimum of two steps during
    testing. [#1627](https://github.com/schemathesis/schemathesis/issues/1627) If you use
    `hypothesis.stateful.run_state_machine_as_test` to run your stateful
    tests, please use the `run` method on your state machine class
    instead. This change requires upgrading `Hypothesis` to at least
    version `6.68.1`.

## [3.18.2](https://github.com/schemathesis/schemathesis/compare/v3.18.1...v3.18.2) - 2023-02-08

### :racing_car: Performance

-   Modify values in-place inside built-in `map` functions as there is
    no need to copy them.
-   Update `hypothesis-jsonschema` to `0.22.1` for up to 30% faster data
    generation in some workflows.

## [3.18.1](https://github.com/schemathesis/schemathesis/compare/v3.18.0...v3.18.1) - 2023-02-06

### :wrench: Changed

-   Stateful testing: Only make stateful requests when stateful data is
    available from another operation. This change significantly reduces
    the number of API calls that likely will fail because of absence of
    stateful data. [#1669](https://github.com/schemathesis/schemathesis/issues/1669)

### :racing_car: Performance

-   Do not merge component schemas into the currently tested schema if
    they are not referenced by it. Originally all schemas were merged to
    make them visible to `hypothesis-jsonschema`, but they imply
    significant overhead. [#1180](https://github.com/schemathesis/schemathesis/issues/1180)
-   Use a faster, specialized version of `deepcopy`.

## [3.18.0](https://github.com/schemathesis/schemathesis/compare/v3.17.5...v3.18.0) - 2023-02-01

### :rocket: Added

-   Extra information to VCR cassettes.

-   The `--contrib-unique-data` CLI option that forces Schemathesis to
    generate unique test cases only. This feature is also available as a
    hook in `schemathesis.contrib.unique_data`.

-   A few decorators & functions that provide a simpler API to extend Schemathesis:
    -   `schemathesis.auth()` for authentication providers;
    -   `schemathesis.check` for checks;
    -   `schemathesis.hook` & `BaseSchema.hook` for hooks;
    -   `schemathesis.serializer` for serializers;
    -   `schemathesis.target` for targets;
    -   `schemathesis.openapi.format` for custom OpenAPI formats.
    -   `schemathesis.graphql.scalar` for GraphQL scalars.

-   Open API: UUID format generation via the
    `schemathesis.contrib.openapi.formats.uuid` extension You could
    enable it via the `--contrib-openapi-formats-uuid` CLI option.

### :wrench: Changed

-   Build: Switch the build backend to [Hatch](https://hatch.pypa.io/).
-   Relax requirements for `attrs`. [#1643](https://github.com/schemathesis/schemathesis/issues/1643)
-   Avoid occasional empty lines in cassettes.

### :wastebasket: Deprecated

-   `schemathesis.register_check` in favor of `schemathesis.check`.
-   `schemathesis.register_target` in favor of `schemathesis.target`.
-   `schemathesis.register_string_format` in favor of
    `schemathesis.openapi.format`.
-   `schemathesis.graphql.register_scalar` in favor of
    `schemathesis.graphql.scalar`.
-   `schemathesis.auth.register` in favor of `schemathesis.auth`.

### :bug: Fixed

-   Remove recursive references from the last reference resolution
    level. It works on the best effort basis and does not cover all
    possible cases. [#947](https://github.com/schemathesis/schemathesis/issues/947)
-   Invalid cassettes when headers contain characters with a special
    meaning in YAML.
-   Properly display flaky deadline errors.
-   Internal error when the `utf8_bom` fixup is used for WSGI apps.
-   Printing header that are set explicitly via `get_call_kwargs` in
    stateful testing. [#828](https://github.com/schemathesis/schemathesis/issues/828)
-   Display all explicitly defined headers in the generated cURL
    command.
-   Replace `starlette.testclient.TestClient` with
    `starlette_testclient.TestClient` to keep compatibility with newer
    `starlette` versions. [#1637](https://github.com/schemathesis/schemathesis/issues/1637)

### :racing_car: Performance

-   Running negative tests filters out less data.
-   Schema loading: Try a faster loader first if an HTTP response or a
    file is expected to be JSON.

## [3.17.5](https://github.com/schemathesis/schemathesis/compare/v3.17.4...v3.17.5) - 2022-11-08

### :rocket: Added

-   Python 3.11 support. [#1632](https://github.com/schemathesis/schemathesis/issues/1632)

### :bug: Fixed

-   Allow `Werkzeug<=2.2.2`. [#1631](https://github.com/schemathesis/schemathesis/issues/1631)

## [3.17.4](https://github.com/schemathesis/schemathesis/compare/v3.17.3...v3.17.4) - 2022-10-19

### :bug: Fixed

-   Appending an extra slash to the `/` path. [#1625](https://github.com/schemathesis/schemathesis/issues/1625)

## [3.17.3](https://github.com/schemathesis/schemathesis/compare/v3.17.2...v3.17.3) - 2022-10-10

### :bug: Fixed

-   Missing `httpx` dependency. [#1614](https://github.com/schemathesis/schemathesis/issues/1614)

## [3.17.2](https://github.com/schemathesis/schemathesis/compare/v3.17.1...v3.17.2) - 2022-08-27

### :bug: Fixed

-   Insufficient timeout for report uploads.

## [3.17.1](https://github.com/schemathesis/schemathesis/compare/v3.17.0...v3.17.1) - 2022-08-19

### :wrench: Changed

-   Support `requests==2.28.1`.

## [3.17.0](https://github.com/schemathesis/schemathesis/compare/v3.16.5...v3.17.0) - 2022-08-17

### :rocket: Added

-   Support for exception groups in newer `Hypothesis` versions. [#1592](https://github.com/schemathesis/schemathesis/issues/1592)
-   A way to generate negative and positive test cases within the same
    CLI run via `-D all`.

### :bug: Fixed

-   Allow creating APIs in Schemathesis.io by name when the schema is
    passed as a file.
-   Properly trim tracebacks on `Hypothesis>=6.54.0`.
-   Skipping negative tests when they should not be skipped.

### :wrench: Changed

-   **pytest**: Generate positive & negative within the same test node.
-   **CLI**: Warning if there are too many HTTP 403 API responses.
-   **Runner**: `BeforeExecution.data_generation_method` and
    `AfterExecution.data_generation_method` changed to lists of
    `DataGenerationMethod` as the same test may contain data coming from
    different data generation methods.

## [3.16.5](https://github.com/schemathesis/schemathesis/compare/v3.16.4...v3.16.5) - 2022-08-11

### :bug: Fixed

-   CLI: Hanging on `CTRL-C` when `--report` is enabled.
-   Internal error when GraphQL schema has its root types renamed. [#1591](https://github.com/schemathesis/schemathesis/issues/1591)

## [3.16.4](https://github.com/schemathesis/schemathesis/compare/v3.16.3...v3.16.4) - 2022-08-09

### :wrench: Changed

-   Suggest using `--wait-for-schema` if API schema is not available.

## [3.16.3](https://github.com/schemathesis/schemathesis/compare/v3.16.2...v3.16.3) - 2022-08-08

### :rocket: Added

-   CLI: `--max-failures=N` option to exit after first `N` failures or
    errors. [#1580](https://github.com/schemathesis/schemathesis/issues/1580)
-   CLI: `--wait-for-schema=N` option to automatically retry schema
    loading for `N` seconds. [#1582](https://github.com/schemathesis/schemathesis/issues/1582)
-   CLI: Display old and new payloads in `st replay` when the `-v`
    option is passed. [#1584](https://github.com/schemathesis/schemathesis/issues/1584)

### :bug: Fixed

-   Internal error on generating negative tests for query parameters
    with `explode: true`.

## [3.16.2](https://github.com/schemathesis/schemathesis/compare/v3.16.1...v3.16.2) - 2022-08-05

### :rocket: Added

-   CLI: Warning if **ALL** API responses are HTTP 404.
-   The `after_load_schema` hook, which is designed for modifying the
    loaded API schema before running tests. For example, you can use it
    to add Open API links to your schema via `schema.add_link`.
-   New `utf8_bom` fixup. It helps to mitigate JSON decoding errors
    inside the `response_schema_conformance` check when payload contains
    BOM. [#1563](https://github.com/schemathesis/schemathesis/issues/1563)

### :bug: Fixed

-   Description of `-v` or `--verbosity` option for CLI.

### :wrench: Changed

-   Execute `before_call` / `after_call` hooks inside the `call_*`
    methods. It makes them available for the `pytest` integration.

## [3.16.1](https://github.com/schemathesis/schemathesis/compare/v3.16.0...v3.16.1) - 2022-07-29

### :rocket: Added

-   CLI: Warning if the API returns too many HTTP 401.
-   Add `SCHEMATHESIS_BASE_URL` environment variable for specifying
    `--base-url` in CLI.
-   Collect anonymized CLI usage telemetry when reports are uploaded. We
    do not collect any free-form values you use in your CLI, except for
    header names. Instead, we measure how many times you use each
    free-form option in this command. Additionally we count all
    non-default hook types only by hook name.

> [!IMPORTANT]
> You can disable usage this with the
> `--schemathesis-io-telemetry=false` CLI option or the
> `SCHEMATHESIS_TELEMETRY=false` environment variable.

## [3.16.0](https://github.com/schemathesis/schemathesis/compare/v3.15.6...v3.16.0) - 2022-07-22

### :rocket: Added

-   Report uploading to Schemathesis.io via the `--report` CLI option.

### :wrench: Changed

-   Do not validate schemas by default in the `pytest` integration.
-   CLI: Display test run environment metadata only if `-v` is provided.
-   CLI: Do not display headers automatically added by `requests` in
    code samples.

### :bug: Fixed

-   Do not report optional headers as missing.
-   Compatibility with `hypothesis>=6.49`. [#1538](https://github.com/schemathesis/schemathesis/issues/1538)
-   Handling of `unittest.case.SkipTest` emitted by newer Hypothesis
    versions.
-   Generating invalid headers when their schema has `array` or `object`
    types.

### :fire: Removed

-   Previously, data was uploaded to Schemathesis.io when the proper
    credentials were specified. This release removes this behavior. From
    now on, every upload requires the explicit `--report` CLI option.
-   Textual representation of HTTP requests in CLI output in order to
    decrease verbosity and avoid showing the same data in multiple
    places.

## [3.15.6](https://github.com/schemathesis/schemathesis/compare/v3.15.5...v3.15.6) - 2022-06-23

### :bug: Fixed

-   Do not discard dots (`.`) in OpenAPI expressions during parsing.

## [3.15.5](https://github.com/schemathesis/schemathesis/compare/v3.15.4...v3.15.5) - 2022-06-21

### :bug: Fixed

-   `TypeError` when using `--auth-type=digest` in CLI.

## [3.15.4](https://github.com/schemathesis/schemathesis/compare/v3.15.3...v3.15.4) - 2022-06-06

### :rocket: Added

-   Support generating data for Open API request payloads with wildcard
    media types. [#1526](https://github.com/schemathesis/schemathesis/issues/1526)

### :wrench: Changed

-   Mark tests as skipped if there are no explicit examples and
    `--hypothesis-phases=explicit` is used. [#1323](https://github.com/schemathesis/schemathesis/issues/1323)
-   Parse all YAML mapping keys as strings, ignoring the YAML grammar
    rules. For example, `on: true` will be parsed as `{"on": True}`
    instead of `{True: True}`. Even though YAML does not restrict keys
    to strings, in the Open API and JSON Schema context, this
    restriction is implied because the underlying data model comes from
    JSON.
-   **INTERNAL**: Improve flexibility of event serialization.
-   **INTERNAL**: Store request / response history in `SerializedCheck`.

## [3.15.3](https://github.com/schemathesis/schemathesis/compare/v3.15.2...v3.15.3) - 2022-05-28

### :bug: Fixed

-   Deduplication of failures caused by malformed JSON payload. [#1518](https://github.com/schemathesis/schemathesis/issues/1518)
-   Do not re-raise `InvalidArgument` exception as `InvalidSchema` in
    non-Schemathesis tests. [#1514](https://github.com/schemathesis/schemathesis/issues/1514)

## [3.15.2](https://github.com/schemathesis/schemathesis/compare/v3.15.1...v3.15.2) - 2022-05-09

### :bug: Fixed

-   Avoid generating negative query samples that `requests` will treat
    as an empty query.
-   Editable installation via `pip`.

## [3.15.1](https://github.com/schemathesis/schemathesis/compare/v3.15.0...v3.15.1) - 2022-05-03

### :rocket: Added

-   **OpenAPI**: Expose `APIOperation.get_security_requirements` that
    returns a list of security requirements applied to the API operation
-   Attach originally failed checks to "grouped" exceptions.

### :bug: Fixed

-   Internal error when Schemathesis doesn't have permission to create
    its `hosts.toml` file.
-   Do not show internal Hypothesis warning multiple times when the
    Hypothesis database directory is not usable.
-   Do not print not relevant Hypothesis reports when run in CI.
-   Invalid `verbose_name` value in `SerializedCase` for GraphQL tests.

## [3.15.0](https://github.com/schemathesis/schemathesis/compare/v3.14.2...v3.15.0) - 2022-05-01

### :rocket: Added

-   **GraphQL**: Mutations supports. Schemathesis will generate random
    mutations by default from now on.
-   **GraphQL**: Support for registering strategies to generate custom
    scalars.
-   Custom auth support for schemas created via `from_pytest_fixture`.

### :wrench: Changed

-   Do not encode payloads in cassettes as base64 by default. This
    change makes Schemathesis match the default Ruby's VCR behavior and
    leads to more human-readable cassettes. Use
    `--cassette-preserve-exact-body-bytes` to restore the old behavior. [#1413](https://github.com/schemathesis/schemathesis/issues/1413)
-   Bump `hypothesis-graphql` to `0.9.0`.
-   Avoid simultaneous authentication requests inside auth providers
    when caching is enabled.
-   Reduce the verbosity of `pytest` output. A few internal frames and
    the "Falsifying example" block are removed from the output.
-   Skip negative tests on API operations that are not possible to
    negate. [#1463](https://github.com/schemathesis/schemathesis/issues/1463)
-   Make it possible to generate negative tests if at least one
    parameter can be negated.
-   Treat flaky errors as failures and display full report about the
    failure. [#1081](https://github.com/schemathesis/schemathesis/issues/1081)
-   Do not duplicate failing explicit example in the
    `HYPOTHESIS OUTPUT` CLI output section. [#881](https://github.com/schemathesis/schemathesis/issues/881)

### :bug: Fixed

-   **GraphQL**: Semantically invalid queries without aliases.
-   **GraphQL**: Rare crashes on invalid schemas.
-   Internal error inside `BaseOpenAPISchema.validate_response` on
    `requests>=2.27` when response body contains malformed JSON. [#1485](https://github.com/schemathesis/schemathesis/issues/1485)
-   `schemathesis.from_pytest_fixture`: Display each failure if
    Hypothesis found multiple of them.

### :racing_car: Performance

-   **GraphQL**: Over 2x improvement from internal optimizations.

## [3.14.2](https://github.com/schemathesis/schemathesis/compare/v3.14.1...v3.14.2) - 2022-04-21

### :rocket: Added

-   Support for auth customization & automatic refreshing. [#966](https://github.com/schemathesis/schemathesis/issues/966)

## [3.14.1](https://github.com/schemathesis/schemathesis/compare/v3.14.0...v3.14.1) - 2022-04-18

### :bug: Fixed

-   Using `@schema.parametrize` with test methods on `pytest>=7.0`.

## [3.14.0](https://github.com/schemathesis/schemathesis/compare/v3.13.9...v3.14.0) - 2022-04-17

### :rocket: Added

-   Open API link name customization via the `name` argument to
    `schema.add_link`.
-   `st` as an alias to the `schemathesis` command line entrypoint.
-   `st auth login` / `st auth logout` to authenticate with
    Schemathesis.io.
-   `X-Schemathesis-TestCaseId` header to help to distinguish test cases
    on the application side. [#1303](https://github.com/schemathesis/schemathesis/issues/1303)
-   Support for comma separated lists in the `--checks` CLI option. [#1373](https://github.com/schemathesis/schemathesis/issues/1373)
-   Hypothesis Database configuration for CLI via the
    `--hypothesis-database` option. [#1326](https://github.com/schemathesis/schemathesis/issues/1326)
-   Make the `SCHEMA` CLI argument accept API names from
    Schemathesis.io.

### :wrench: Changed

-   Enable Open API links traversal by default. To disable it, use
    `--stateful=none`.
-   Do not validate API schema by default. To enable it back, use
    `--validate-schema=true`.
-   Add the `api_name` CLI argument to upload data to Schemathesis.io.
-   Show response status code on failing checks output in CLI.
-   Improve error message on malformed Open API path templates (like
    `/foo}/`). [#1372](https://github.com/schemathesis/schemathesis/issues/1372)
-   Improve error message on malformed media types that appear in the
    schema or in response headers. [#1382](https://github.com/schemathesis/schemathesis/issues/1382)
-   Relax dependencies on `pyyaml` and `click`.
-   Add `--cassette-path` that is going to replace
    `--store-network-log`. The old option is deprecated and will be
    removed in Schemathesis `4.0`

### :bug: Fixed

-   Show the proper Hypothesis configuration in the CLI output. [#1445](https://github.com/schemathesis/schemathesis/issues/1445)
-   Missing `source` attribute in the `Case.partial_deepcopy`
    implementation. [#1429](https://github.com/schemathesis/schemathesis/issues/1429)
-   Duplicated failure message from `content_type_conformance` and
    `response_schema_conformance` checks when the checked response has
    no `Content-Type` header. [#1394](https://github.com/schemathesis/schemathesis/issues/1394)
-   Not copied `case` & `response` inside `Case.validate_response`.
-   Ignored `pytest.mark` decorators when they are applied before
    `schema.parametrize` if the schema is created via
    `from_pytest_fixture`. [#1378](https://github.com/schemathesis/schemathesis/issues/1378)

## [3.13.9](https://github.com/schemathesis/schemathesis/compare/v3.13.8...v3.13.9) - 2022-04-14

### :bug: Fixed

-   Compatibility with `pytest-asyncio>=0.17.1`. [#1452](https://github.com/schemathesis/schemathesis/issues/1452)

## [3.13.8](https://github.com/schemathesis/schemathesis/compare/v3.13.7...v3.13.8) - 2022-04-05

### :bug: Fixed

-   Missing `media_type` in the `Case.partial_deepcopy` implementation.
    It led to missing payload in failure reproduction code samples.

## [3.13.7](https://github.com/schemathesis/schemathesis/compare/v3.13.6...v3.13.7) - 2022-04-02

### :rocket: Added

-   Support for `Hypothesis>=6.41.0`. [#1425](https://github.com/schemathesis/schemathesis/issues/1425)

## [3.13.6](https://github.com/schemathesis/schemathesis/compare/v3.13.5...v3.13.6) - 2022-03-31

### :wrench: Changed

-   Deep-clone `Response` instances before passing to check functions.

## [3.13.5](https://github.com/schemathesis/schemathesis/compare/v3.13.4...v3.13.5) - 2022-03-31

### :wrench: Changed

-   Deep-clone `Case` instances before passing to check functions.

## [3.13.4](https://github.com/schemathesis/schemathesis/compare/v3.13.3...v3.13.4) - 2022-03-29

### :rocket: Added

-   Support for `Werkzeug>=2.1.0`. [#1410](https://github.com/schemathesis/schemathesis/issues/1410)

### :wrench: Changed

-   Validate `requests` kwargs to catch cases when the ASGI integration
    is used, but the proper ASGI client is not supplied. [#1335](https://github.com/schemathesis/schemathesis/issues/1335)

## [3.13.3](https://github.com/schemathesis/schemathesis/compare/v3.13.2...v3.13.3) - 2022-02-20

### :rocket: Added

-   `--request-tls-verify` CLI option for the `replay` command. It
    controls whether Schemathesis verifies the server's TLS certificate.
    You can also pass the path to a CA_BUNDLE file for private certs. [#1395](https://github.com/schemathesis/schemathesis/issues/1395)
-   Support for client certificate authentication with `--request-cert`
    and `--request-cert-key` arguments for the `replay` command.

## [3.13.2](https://github.com/schemathesis/schemathesis/compare/v3.13.1...v3.13.2) - 2022-02-16

### :wrench: Changed

-   Use Schemathesis default User-Agent when communicating with SaaS.

### :bug: Fixed

-   Use the same `correlation_id` in `BeforeExecution` and
    `AfterExecution` events if the API schema contains an error that
    causes an `InvalidSchema` exception during test execution.
-   Use `full_path` in error messages in recoverable schema-level
    errors. It makes events generated in such cases consistent with
    usual events.

## [3.13.1](https://github.com/schemathesis/schemathesis/compare/v3.13.0...v3.13.1) - 2022-02-10

### :rocket: Added

-   `APIOperation.iter_parameters` helper to iterate over all
    parameters.

### :bug: Fixed

-   Properly handle error if Open API parameter doesn't have `content`
    or `schema` keywords.

## [3.13.0](https://github.com/schemathesis/schemathesis/compare/v3.12.3...v3.13.0) - 2022-02-09

### :wrench: Changed

-   Update integration with Schemathesis.io.
-   Always show traceback for errors in Schemathesis.io integration.

## [3.12.3](https://github.com/schemathesis/schemathesis/compare/v3.12.2...v3.12.3) - 2022-01-13

### :bug: Fixed

-   Generating illegal unicode surrogates in queries. [#1370](https://github.com/schemathesis/schemathesis/issues/1370)

## [3.12.2](https://github.com/schemathesis/schemathesis/compare/v3.12.1...v3.12.2) - 2022-01-12

### :bug: Fixed

-   Not-escaped single quotes in generated Python code samples. [#1359](https://github.com/schemathesis/schemathesis/issues/1359)

## [3.12.1](https://github.com/schemathesis/schemathesis/compare/v3.12.0...v3.12.1) - 2021-12-31

### :bug: Fixed

-   Improper handling of `base_url` in `call_asgi`, when the base URL
    has a non-empty base path. [#1366](https://github.com/schemathesis/schemathesis/issues/1366)

## [3.12.0](https://github.com/schemathesis/schemathesis/compare/v3.11.7...v3.12.0) - 2021-12-29

### :wrench: Changed

-   Upgrade `typing-extensions` to `>=3.7,<5`.
-   Upgrade `jsonschema` to `^4.3.2`.
-   Upgrade `hypothesis-jsonschema` to `>=0.22.0`.

### :bug: Fixed

-   Generating values not compliant with the ECMAScript regex syntax. [#1350](https://github.com/schemathesis/schemathesis/issues/1350), [#1241](https://github.com/schemathesis/schemathesis/issues/1241)

### :fire: Removed

-   Support for Python 3.6.

## [3.11.7](https://github.com/schemathesis/schemathesis/compare/v3.11.6...v3.11.7) - 2021-12-23

### :rocket: Added

-   Support for Python 3.10. [#1292](https://github.com/schemathesis/schemathesis/issues/1292)

## [3.11.6](https://github.com/schemathesis/schemathesis/compare/v3.11.5...v3.11.6) - 2021-12-20

### :rocket: Added

-   Support for client certificate authentication with `--request-cert`
    and `--request-cert-key` arguments. [#1173](https://github.com/schemathesis/schemathesis/issues/1173)
-   Support for `readOnly` and `writeOnly` Open API keywords. [#741](https://github.com/schemathesis/schemathesis/issues/741)

## [3.11.5](https://github.com/schemathesis/schemathesis/compare/v3.11.4...v3.11.5) - 2021-12-04

### :wrench: Changed

-   Generate tests for API operations with the HTTP `TRACE` method on
    Open API 2.0.

## [3.11.4](https://github.com/schemathesis/schemathesis/compare/v3.11.3...v3.11.4) - 2021-12-03

### :wrench: Changed

-   Add `AfterExecution.data_generation_method`.
-   Minor changes to the Schemathesis.io integration.

## [3.11.3](https://github.com/schemathesis/schemathesis/compare/v3.11.2...v3.11.3) - 2021-12-02

### :bug: Fixed

-   Silently failing to detect numeric status codes when the schema
    contains a shared `parameters` key. [#1343](https://github.com/schemathesis/schemathesis/issues/1343)
-   Not raising an error when tests generated by schemas loaded with
    `from_pytest_fixture` match no API operations. [#1342](https://github.com/schemathesis/schemathesis/issues/1342)

## [3.11.2](https://github.com/schemathesis/schemathesis/compare/v3.11.1...v3.11.2) - 2021-11-30

### :wrench: Changed

-   Use `name` & `data_generation_method` parameters to subtest context
    instead of `path` & `method`. It allows the end-user to disambiguate
    among subtest reports.
-   Raise an error if a test function wrapped with `schema.parametrize`
    matches no API operations. [#1336](https://github.com/schemathesis/schemathesis/issues/1336)

### :bug: Fixed

-   Handle `KeyboardInterrupt` that happens outside of the main test
    loop inside the runner. It makes interrupt handling consistent,
    independent at what point it happens. [#1325](https://github.com/schemathesis/schemathesis/issues/1325)
-   Respect the `data_generation_methods` config option defined on a
    schema instance when it is loaded via `from_pytest_fixture`. [#1331](https://github.com/schemathesis/schemathesis/issues/1331)
-   Ignored hooks defined on a schema instance when it is loaded via
    `from_pytest_fixture`. [#1340](https://github.com/schemathesis/schemathesis/issues/1340)

## [3.11.1](https://github.com/schemathesis/schemathesis/compare/v3.11.0...v3.11.1) - 2021-11-20

### :wrench: Changed

-   Update `click` and `PyYaml` dependency versions. [#1328](https://github.com/schemathesis/schemathesis/issues/1328)

## [3.11.0](https://github.com/schemathesis/schemathesis/compare/v3.10.1...v3.11.0) - 2021-11-03

### :wrench: Changed

-   Show `cURL` code samples by default instead of Python. [#1269](https://github.com/schemathesis/schemathesis/issues/1269)
-   Improve reporting of `jsonschema` errors which are caused by
    non-string object keys.
-   Store `data_generation_method` in `BeforeExecution`.
-   Use case-insensitive dictionary for `Case.headers`. [#1280](https://github.com/schemathesis/schemathesis/issues/1280)

### :bug: Fixed

-   Pass `data_generation_method` to `Case` for GraphQL schemas.
-   Generation of invalid headers in some cases. [#1142](https://github.com/schemathesis/schemathesis/issues/1142)
-   Unescaped quotes in generated Python code samples on some schemas. [#1030](https://github.com/schemathesis/schemathesis/issues/1030)

### :racing_car: Performance

-   Dramatically improve CLI startup performance for large API schemas.
-   Open API 3: Inline only `components/schemas` before passing schemas
    to `hypothesis-jsonschema`.
-   Generate tests on demand when multiple workers are used during CLI
    runs. [#1287](https://github.com/schemathesis/schemathesis/issues/1287)

## [3.10.1](https://github.com/schemathesis/schemathesis/compare/v3.10.0...v3.10.1) - 2021-10-04

### :rocket: Added

-   `DataGenerationMethod.all` shortcut to get all possible enum
    variants.

### :bug: Fixed

-   Unresolvable dependency due to incompatible changes in the new
    `hypothesis-jsonschema` release. [#1290](https://github.com/schemathesis/schemathesis/issues/1290)

## [3.10.0](https://github.com/schemathesis/schemathesis/compare/v3.9.7...v3.10.0) - 2021-09-13

### :rocket: Added

-   Optional integration with Schemathesis.io.
-   New `before_init_operation` hook.
-   **INTERNAL**. `description` attribute for all parsed parameters
    inside `APIOperation`.
-   Timeouts when loading external schema components or external
    examples.

### :wrench: Changed

-   Pin `werkzeug` to `>=0.16.0`.
-   **INTERNAL**. `OpenAPI20CompositeBody.definition` type to
    `List[OpenAPI20Parameter]`.
-   Open API schema loaders now also accept single
    `DataGenerationMethod` instances for the `data_generation_methods`
    argument. [#1260](https://github.com/schemathesis/schemathesis/issues/1260)
-   Improve error messages when the loaded API schema is not in JSON or
    YAML. [#1262](https://github.com/schemathesis/schemathesis/issues/1262)

### :bug: Fixed

-   Internal error in `make_case` calls for GraphQL schemas.
-   `TypeError` on `case.call` with bytes data on GraphQL schemas.
-   Worker threads may not be immediately stopped on SIGINT. [#1066](https://github.com/schemathesis/schemathesis/issues/1066)
-   Re-used referenced objects during inlining. Now they are
    independent.
-   Rewrite not resolved remote references to local ones. [#986](https://github.com/schemathesis/schemathesis/issues/986)
-   Stop worker threads on failures with `exit_first` enabled. [#1204](https://github.com/schemathesis/schemathesis/issues/1204)
-   Properly report all failures when custom checks are passed to
    `case.validate_response`.

### :racing_car: Performance

-   Avoid using filters for header values when is not necessary.

## [3.9.7](https://github.com/schemathesis/schemathesis/compare/v3.9.6...v3.9.7) - 2021-07-26

### :rocket: Added

-   New `process_call_kwargs` CLI hook. [#1233](https://github.com/schemathesis/schemathesis/issues/1233)

### :wrench: Changed

-   Check non-string response status codes when Open API links are
    collected. [#1226](https://github.com/schemathesis/schemathesis/issues/1226)

## [3.9.6](https://github.com/schemathesis/schemathesis/compare/v3.9.5...v3.9.6) - 2021-07-15

### :rocket: Added

-   New `before_call` and `after_call` CLI hooks. [#1224](https://github.com/schemathesis/schemathesis/issues/1224), [#700](https://github.com/schemathesis/schemathesis/issues/700)

## [3.9.5](https://github.com/schemathesis/schemathesis/compare/v3.9.4...v3.9.5) - 2021-07-14

### :bug: Fixed

-   Preserve non-body parameter types in requests during Open API
    runtime expression evaluation.

## [3.9.4](https://github.com/schemathesis/schemathesis/compare/v3.9.3...v3.9.4) - 2021-07-09

### :bug: Fixed

-   `KeyError` when the `response_schema_conformance` check is executed
    against responses without schema definition. [#1220](https://github.com/schemathesis/schemathesis/issues/1220)
-   `TypeError` during negative testing on Open API schemas with
    parameters that have non-default `style` value. [#1208](https://github.com/schemathesis/schemathesis/issues/1208)

## [3.9.3](https://github.com/schemathesis/schemathesis/compare/v3.9.2...v3.9.3) - 2021-06-22

### :rocket: Added

-   `ExecutionEvent.is_terminal` attribute that indicates whether an
    event is the last one in the stream.

### :bug: Fixed

-   When `EventStream.stop` is called, the next event always is the last
    one.

## [3.9.2](https://github.com/schemathesis/schemathesis/compare/v3.9.1...v3.9.2) - 2021-06-16

### :wrench: Changed

-   Return `response` from `Case.call_and_validate`.

### :bug: Fixed

-   Incorrect deduplication applied to response schema conformance
    failures that happen to have the same failing validator but
    different input values. [#907](https://github.com/schemathesis/schemathesis/issues/907)

## [3.9.1](https://github.com/schemathesis/schemathesis/compare/v3.9.0...v3.9.1) - 2021-06-13

### :wrench: Changed

-   `ExecutionEvent.asdict` adds the `event_type` field which is the
    event class name.
-   Add API schema to the `Initialized` event.
-   **Internal**: Add `SerializedCase.cookies`
-   Convert all `FailureContext` class attributes to instance
    attributes. For simpler serialization via `attrs`.

## [3.9.0](https://github.com/schemathesis/schemathesis/compare/v3.8.0...v3.9.0) - 2021-06-07

### :rocket: Added

-   GraphQL support in CLI. [#746](https://github.com/schemathesis/schemathesis/issues/746)
-   A way to stop the Schemathesis runner's event stream manually via
    `events.stop()` / `events.finish()` methods. [#1202](https://github.com/schemathesis/schemathesis/issues/1202)

### :wrench: Changed

-   Avoid `pytest` warnings when internal Schemathesis classes are in
    the test module scope.

## [3.8.0](https://github.com/schemathesis/schemathesis/compare/v3.7.8...v3.8.0) - 2021-06-03

### :rocket: Added

-   Negative testing. [#65](https://github.com/schemathesis/schemathesis/issues/65)
-   `Case.data_generation_method` attribute that provides the
    information of the underlying data generation method (e.g. positive
    or negative)

### :wrench: Changed

-   Raise `UsageError` if `schema.parametrize` or `schema.given` are
    applied to the same function more than once. [#1194](https://github.com/schemathesis/schemathesis/issues/1194)
-   Python values of `True`, `False` and `None` are converted to their
    JSON equivalents when generated for path parameters or query. [#1166](https://github.com/schemathesis/schemathesis/issues/1166)
-   Bump `hypothesis-jsonschema` version. It allows the end-user to
    override known string formats.
-   Bump `hypothesis` version.
-   `APIOperation.make_case` behavior. If no `media_type` is passed
    along with `body`, then it tries to infer the proper media type and
    raises an error if it is not possible. [#1094](https://github.com/schemathesis/schemathesis/issues/1094)

### :bug: Fixed

-   Compatibility with `hypothesis>=6.13.3`.

## [3.7.8](https://github.com/schemathesis/schemathesis/compare/v3.7.7...v3.7.8) - 2021-06-02

### :bug: Fixed

-   Open API `style` & `explode` for parameters derived from security
    definitions.

## [3.7.7](https://github.com/schemathesis/schemathesis/compare/v3.7.6...v3.7.7) - 2021-06-01

### :bug: Fixed

-   Apply the Open API's `style` & `explode` keywords to explicit
    examples. [#1190](https://github.com/schemathesis/schemathesis/issues/1190)

## [3.7.6](https://github.com/schemathesis/schemathesis/compare/v3.7.5...v3.7.6) - 2021-05-31

### :bug: Fixed

-   Disable filtering optimization for headers when there are keywords
    other than `type`. [#1189](https://github.com/schemathesis/schemathesis/issues/1189)

## [3.7.5](https://github.com/schemathesis/schemathesis/compare/v3.7.4...v3.7.5) - 2021-05-31

### :bug: Fixed

-   Too much filtering in headers that have schemas with the `pattern`
    keyword. [#1189](https://github.com/schemathesis/schemathesis/issues/1189)

## [3.7.4](https://github.com/schemathesis/schemathesis/compare/v3.7.3...v3.7.4) - 2021-05-28

### :wrench: Changed

-   **Internal**: `SerializedCase.path_template` returns path templates
    as they are in the schema, without base path.

## [3.7.3](https://github.com/schemathesis/schemathesis/compare/v3.7.2...v3.7.3) - 2021-05-28

### :bug: Fixed

-   Invalid multipart payload generated for unusual schemas for the
    `multipart/form-data` media type.

### :racing_car: Performance

-   Reduce the amount of filtering needed to generate valid headers and
    cookies.

## [3.7.2](https://github.com/schemathesis/schemathesis/compare/v3.7.1...v3.7.2) - 2021-05-27

### :rocket: Added

-   `SerializedCase.media_type` that stores the information about what
    media type was used for a particular case.

### :bug: Fixed

-   Internal error on unusual schemas for the `multipart/form-data`
    media type. [#1152](https://github.com/schemathesis/schemathesis/issues/1152)
-   Ignored explicit `Content-Type` override in
    `Case.as_requests_kwargs`.

## [3.7.1](https://github.com/schemathesis/schemathesis/compare/v3.7.0...v3.7.1) - 2021-05-23

### :rocket: Added

-   **Internal**: `FailureContext.title` attribute that gives a short
    failure description.
-   **Internal**: `FailureContext.message` attribute that gives a longer
    failure description.

### :wrench: Changed

-   Rename `JSONDecodeErrorContext.message` to
    `JSONDecodeErrorContext.validation_message` for consistency.
-   Store the more precise `schema` & `instance` in
    `ValidationErrorContext`.
-   Rename `ResponseTimeout` to `RequestTimeout`.

## [3.7.0](https://github.com/schemathesis/schemathesis/compare/v3.6.11...v3.7.0) - 2021-05-23

### :rocket: Added

-   Additional context for each failure coming from the runner. It
    allows the end-user to customize failure formatting.

### :wrench: Changed

-   Use different exception classes for `not_a_server_error` and
    `status_code_conformance` checks. It improves the variance of found
    errors.
-   All network requests (not WSGI) now have the default timeout of 10
    seconds. If the response is time-outing, Schemathesis will report it
    as a failure. It also solves the case when the tested app hangs. [#1164](https://github.com/schemathesis/schemathesis/issues/1164)
-   The default test duration deadline is extended to 15 seconds.

## [3.6.11](https://github.com/schemathesis/schemathesis/compare/v3.6.10...v3.6.11) - 2021-05-20

### :rocket: Added

-   Internal: `BeforeExecution.verbose_name` &
    `SerializedCase.verbose_name` that reflect specification-specific
    API operation name.

## [3.6.10](https://github.com/schemathesis/schemathesis/compare/v3.6.9...v3.6.10) - 2021-05-17

### :wrench: Changed

-   Explicitly add `colorama` to project's dependencies.
-   Bump `hypothesis-jsonschema` version.

## [3.6.9](https://github.com/schemathesis/schemathesis/compare/v3.6.8...v3.6.9) - 2021-05-14

### :bug: Fixed

-   Ignored `$ref` keyword in schemas with deeply nested references. [#1167](https://github.com/schemathesis/schemathesis/issues/1167)
-   Ignored Open API specific keywords & types in schemas with deeply
    nested references. [#1162](https://github.com/schemathesis/schemathesis/issues/1162)

## [3.6.8](https://github.com/schemathesis/schemathesis/compare/v3.6.7...v3.6.8) - 2021-05-13

### :wrench: Changed

-   Relax dependency on `starlette` to `>=0.13,<1`. [#1160](https://github.com/schemathesis/schemathesis/issues/1160)

## [3.6.7](https://github.com/schemathesis/schemathesis/compare/v3.6.6...v3.6.7) - 2021-05-12

### :bug: Fixed

-   Missing support for the `date` string format (only `full-date` was
    supported).

## [3.6.6](https://github.com/schemathesis/schemathesis/compare/v3.6.5...v3.6.6) - 2021-05-07

### :wrench: Changed

-   Improve error message for failing Hypothesis deadline healthcheck
    in CLI. [#880](https://github.com/schemathesis/schemathesis/issues/880)

## [3.6.5](https://github.com/schemathesis/schemathesis/compare/v3.6.4...v3.6.5) - 2021-05-07

### :rocket: Added

-   Support for disabling ANSI color escape codes via the
    `NO_COLOR \<https://no-color.org/\>`
    environment variable or the `--no-color` CLI option. [#1153](https://github.com/schemathesis/schemathesis/issues/1153)

### :wrench: Changed

-   Generate valid header values for Bearer auth by construction rather
    than by filtering.

## [3.6.4](https://github.com/schemathesis/schemathesis/compare/v3.6.3...v3.6.4) - 2021-04-30

### :wrench: Changed

-   Bump minimum `hypothesis-graphql` version to `0.5.0`. It brings
    support for interfaces and unions and fixes a couple of bugs in
    query generation.

## [3.6.3](https://github.com/schemathesis/schemathesis/compare/v3.6.2...v3.6.3) - 2021-04-20

### :bug: Fixed

-   Bump minimum `hypothesis-graphql` version to `0.4.1`. It fixes [a
    problem](https://github.com/Stranger6667/hypothesis-graphql/issues/30)
    with generating queries with surrogate characters.
-   `UnicodeEncodeError` when sending `application/octet-stream`
    payloads that have no `format: binary` in their schemas. [#1134](https://github.com/schemathesis/schemathesis/issues/1134)

## [3.6.2](https://github.com/schemathesis/schemathesis/compare/v3.6.1...v3.6.2) - 2021-04-15

### :bug: Fixed

-   Windows: `UnicodeDecodeError` during schema loading via the
    `from_path` loader if it contains certain Unicode symbols.
    `from_path` loader defaults to `UTF-8`
    from now on.

## [3.6.1](https://github.com/schemathesis/schemathesis/compare/v3.6.0...v3.6.1) - 2021-04-09

### :bug: Fixed

-   Using parametrized `pytest` fixtures with the `from_pytest_fixture`
    loader. [#1121](https://github.com/schemathesis/schemathesis/issues/1121)

## [3.6.0](https://github.com/schemathesis/schemathesis/compare/v3.5.3...v3.6.0) - 2021-04-04

### :rocket: Added

-   Custom keyword arguments to `schemathesis.graphql.from_url` that are
    proxied to `requests.post`.
-   `from_wsgi`, `from_asgi`, `from_path` and `from_file` loaders for
    GraphQL apps. [#1097](https://github.com/schemathesis/schemathesis/issues/1097), [#1100](https://github.com/schemathesis/schemathesis/issues/1100)
-   Support for `data_generation_methods` and `code_sample_style` in all
    GraphQL loaders.
-   Support for `app` & `base_url` arguments for the
    `from_pytest_fixture` runner.
-   Initial support for GraphQL schemas in the Schemathesis runner.

``` python
import schemathesis

# Load schema
schema = schemathesis.graphql.from_url("http://127.0.0.1:8000/graphql")
# Initialize runner
runner = schemathesis.runner.from_schema(schema)
# Emit events
for event in runner.execute():
    ...
```

**Breaking**

-   Loaders' signatures are unified. Most of the arguments became
    keyword-only. All except the first two for ASGI/WSGI, all except the
    first one for the others. It forces loader calls to be more
    consistent.

``` python
# BEFORE
schema = schemathesis.from_uri("http://example.com/openapi.json", "http://127.0.0.1:8000/", "GET")
# NOW
schema = schemathesis.from_uri("http://example.com/openapi.json", base_url="http://127.0.0.1:8000/", method="GET")
```

### :wrench: Changed

-   Schemathesis generates separate tests for each field defined in the
    GraphQL `Query` type. It makes the testing process unified for both
    Open API and GraphQL schemas.
-   IDs for GraphQL tests use the corresponding `Query` field instead of
    HTTP method & path.
-   Do not show overly verbose raw schemas in Hypothesis output for
    failed GraphQL tests.
-   The `schemathesis.graphql.from_url` loader now uses the usual
    Schemathesis User-Agent.
-   The Hypothesis database now uses separate entries for each API
    operation when executed via CLI. It increases its effectiveness when
    tests are re-run.
-   Module `schemathesis.loaders` is moved to
    `schemathesis.specs.openapi.loaders`.
-   Show a more specific exception on incorrect usage of the `from_path`
    loader in the Schemathesis runner.

### :wastebasket: Deprecated

-   `schemathesis.runner.prepare` will be removed in Schemathesis 4.0.
    Use `schemathesis.runner.from_schema` instead. With this change, the
    schema loading part goes to your code, similar to using the regular
    Schemathesis Python API. It leads to a unified user experience where
    the starting point is API schema loading, which is much clearer than
    passing a callback & keyword arguments to the `prepare` function.

### :bug: Fixed

-   Add the missing `@schema.given` implementation for schemas created
    via the `from_pytest_fixture` loader. [#1093](https://github.com/schemathesis/schemathesis/issues/1093)
-   Silently ignoring some incorrect usages of `@schema.given`.
-   Fixups examples were using the incorrect fixup name.
-   Return type of `make_case` for GraphQL schemas.
-   Missed `operation_id` argument in `from_asgi` loader.

### :fire: Removed

-   Undocumented way to install fixups via the `fixups` argument for
    `schemathesis.runner.prepare` is removed.

## [3.5.3](https://github.com/schemathesis/schemathesis/compare/v3.5.2...v3.5.3) - 2021-03-27

### :bug: Fixed

-   Do not use `importlib-metadata==3.8` in
    dependencies as it causes `RuntimeError`. Ref:
    <https://github.com/python/importlib_metadata/issues/293>

## [3.5.2](https://github.com/schemathesis/schemathesis/compare/v3.5.1...v3.5.2) - 2021-03-24

### :wrench: Changed

-   Prefix worker thread names with `schemathesis_`.

## [3.5.1](https://github.com/schemathesis/schemathesis/compare/v3.5.0...v3.5.1) - 2021-03-23

### :bug: Fixed

-   Encoding for response payloads displayed in the CLI output. [#1073](https://github.com/schemathesis/schemathesis/issues/1073)
-   Use actual charset (from `flask.Response.mimetype_params`) when
    storing WSGI responses rather than defaulting to
    `flask.Response.charset`.

## [3.5.0](https://github.com/schemathesis/schemathesis/compare/v3.4.1...v3.5.0) - 2021-03-22

### :rocket: Added

-   `before_generate_case` hook, that allows the user to modify or
    filter generated `Case` instances. [#1067](https://github.com/schemathesis/schemathesis/issues/1067)

### :bug: Fixed

-   Missing `body` parameters during Open API links processing in CLI. [#1069](https://github.com/schemathesis/schemathesis/issues/1069)
-   Output types for evaluation results of `$response.body` and
    `$request.body` runtime expressions. [#1068](https://github.com/schemathesis/schemathesis/issues/1068)

## [3.4.1](https://github.com/schemathesis/schemathesis/compare/v3.4.0...v3.4.1) - 2021-03-21

### :rocket: Added

-   `event_type` field to the debug output.

## [3.4.0](https://github.com/schemathesis/schemathesis/compare/v3.3.1...v3.4.0) - 2021-03-20

### :rocket: Added

-   `--debug-output-file` CLI option to enable storing the underlying
    runner events in the JSON Lines format in a separate file for
    debugging purposes. [#1059](https://github.com/schemathesis/schemathesis/issues/1059)

### :wrench: Changed

-   Make `Request.body`, `Response.body` and `Response.encoding`
    internal attributes optional. For `Request`, it means that absent
    body will lead to `Request.body` to be `None`. For `Response`,
    `body` will be `None` if the app response did not have any payload.
    Previously these values were empty strings, which was not
    distinguishable from the cases described above. For the end-user, it
    means that in VCR cassettes, fields `request.body` and
    `response.body` may be absent.
-   `models.Status` enum now has string values for more readable
    representation.

## [3.3.1](https://github.com/schemathesis/schemathesis/compare/v3.3.0...v3.3.1) - 2021-03-18

### :bug: Fixed

-   Displaying wrong headers in the `FAILURES` block of the CLI output. [#792](https://github.com/schemathesis/schemathesis/issues/792)

## [3.3.0](https://github.com/schemathesis/schemathesis/compare/v3.2.2...v3.3.0) - 2021-03-17

### :rocket: Added

-   Display failing response payload in the CLI output, similarly to the
    pytest plugin output. [#1050](https://github.com/schemathesis/schemathesis/issues/1050)
-   A way to control which code sample style to use - Python or cURL. [#908](https://github.com/schemathesis/schemathesis/issues/908)

### :bug: Fixed

-   `UnicodeDecodeError` when generating cURL commands for failed test
    case reproduction if the request's body contains non-UTF8
    characters.

**Internal**

-   Extra information to events, emitted by the Schemathesis runner.

## [3.2.2](https://github.com/schemathesis/schemathesis/compare/v3.2.1...v3.2.2) - 2021-03-11

### :rocket: Added

-   Support for Hypothesis 6. [#1013](https://github.com/schemathesis/schemathesis/issues/1013)

## [3.2.1](https://github.com/schemathesis/schemathesis/compare/v3.2.0...v3.2.1) - 2021-03-10

### :bug: Fixed

-   Wrong test results in some cases when the tested schema contains a
    media type that Schemathesis doesn't know how to work with. [#1046](https://github.com/schemathesis/schemathesis/issues/1046)

## [3.2.0](https://github.com/schemathesis/schemathesis/compare/v3.1.3...v3.2.0) - 2021-03-09

### :racing_car: Performance

-   Add an internal caching layer for data generation strategies. It
    relies on the fact that the internal `BaseSchema` structure is not
    mutated over time. It is not directly possible through the public
    API and is discouraged from doing through hook functions.

### :wrench: Changed

-   `APIOperation` and subclasses of `Parameter` are now compared by
    their identity rather than by value.

## [3.1.3](https://github.com/schemathesis/schemathesis/compare/v3.1.2...v3.1.3) - 2021-03-08

### :rocket: Added

-   `count_operations` boolean flag to `runner.prepare`. In case of
    `False` value, Schemathesis won't count the total number of
    operations upfront. It improves performance for the direct `runner`
    usage, especially on large schemas. Schemathesis CLI will still use
    these calculations to display the progress during execution, but
    this behavior may become configurable in the future.

## [3.1.2](https://github.com/schemathesis/schemathesis/compare/v3.1.1...v3.1.2) - 2021-03-08

### :bug: Fixed

-   Percent-encode the generated `.` and `..` strings in path parameters
    to avoid resolving relative paths and changing the tested path
    structure. [#1036](https://github.com/schemathesis/schemathesis/issues/1036)

## [3.1.1](https://github.com/schemathesis/schemathesis/compare/v3.1.0...v3.1.1) - 2021-03-05

### :bug: Fixed

-   Loosen `importlib-metadata` version constraint and update `pyproject.toml`. [#1039](https://github.com/schemathesis/schemathesis/issues/1039)

## [3.1.0](https://github.com/schemathesis/schemathesis/compare/v3.0.9...v3.1.0) - 2021-02-11

### :rocket: Added

-   Support for external examples via the `externalValue` keyword. [#884](https://github.com/schemathesis/schemathesis/issues/884)

### :bug: Fixed

-   Prevent a small terminal width causing a crash (due to negative
    length used in an f-string) when printing percentage
-   Support the latest `cryptography` version in Docker images. [#1033](https://github.com/schemathesis/schemathesis/issues/1033)

## [3.0.9](https://github.com/schemathesis/schemathesis/compare/v3.0.8...v3.0.9) - 2021-02-10

### :bug: Fixed

-   Return a default terminal size to prevent crashes on systems with
    zero-width terminals (some CI/CD servers).

## [3.0.8](https://github.com/schemathesis/schemathesis/compare/v3.0.7...v3.0.8) - 2021-02-04

-   This release updates the documentation to be in-line with the
    current state.

## [3.0.7](https://github.com/schemathesis/schemathesis/compare/v3.0.6...v3.0.7) - 2021-01-31

### :bug: Fixed

-   Docker tags for Buster-based images.

## [3.0.6](https://github.com/schemathesis/schemathesis/compare/v3.0.5...v3.0.6) - 2021-01-31

-   Packaging-only release for Docker images based on Debian Buster. [#1028](https://github.com/schemathesis/schemathesis/issues/1028)

## [3.0.5](https://github.com/schemathesis/schemathesis/compare/v3.0.4...v3.0.5) - 2021-01-30

### :bug: Fixed

-   Allow to use any iterable type for `checks` and `additional_checks`
    arguments to `Case.validate_response`.

## [3.0.4](https://github.com/schemathesis/schemathesis/compare/v3.0.3...v3.0.4) - 2021-01-19

### :bug: Fixed

-   Generating stateful tests, with common parameters behind a
    reference. [#1020](https://github.com/schemathesis/schemathesis/issues/1020)
-   Programmatic addition of Open API links via `add_link` when schema
    validation is disabled and response status codes are noted as
    integers. [#1022](https://github.com/schemathesis/schemathesis/issues/1022)

### :wrench: Changed

-   When operations are resolved by `operationId` then the same
    reference resolving logic is applied as in other cases. This change
    leads to less reference inlining and lower memory consumption for
    deeply nested schemas. [#945](https://github.com/schemathesis/schemathesis/issues/945)

## [3.0.3](https://github.com/schemathesis/schemathesis/compare/v3.0.2...v3.0.3) - 2021-01-18

### :bug: Fixed

-   `Flaky` Hypothesis error during explicit examples generation. [#1018](https://github.com/schemathesis/schemathesis/issues/1018)

## [3.0.2](https://github.com/schemathesis/schemathesis/compare/v3.0.1...v3.0.2) - 2021-01-15

### :bug: Fixed

-   Processing parameters common for multiple API operations if they are
    behind a reference. [#1015](https://github.com/schemathesis/schemathesis/issues/1015)

## [3.0.1](https://github.com/schemathesis/schemathesis/compare/v3.0.0...v3.0.1) - 2021-01-15

### :rocket: Added

-   YAML serialization for `text/yaml`, `text/x-yaml`,
    `application/x-yaml` and `text/vnd.yaml` media types. [#1010](https://github.com/schemathesis/schemathesis/issues/1010).

## [3.0.0](https://github.com/schemathesis/schemathesis/compare/v2.8.6...v3.0.0) - 2021-01-14

### :rocket: Added

-   Support for sending `text/plain` payload as test data. Including
    variants with non-default `charset`. [#850](https://github.com/schemathesis/schemathesis/issues/850), [#939](https://github.com/schemathesis/schemathesis/issues/939)
-   Generating data for all media types defined for an operation. [#690](https://github.com/schemathesis/schemathesis/issues/690)
-   Support for user-defined media types serialization. You can define
    how Schemathesis should handle media types defined in your schema or
    customize existing (like `application/json`).
-   The `response_schema_conformance` check
    now runs on media types that are encoded with JSON. For example,
    `application/problem+json`. [#920](https://github.com/schemathesis/schemathesis/issues/920)
-   Base URL for GraphQL schemas. It allows you to load the schema from
    one place but send test requests to another one. [#934](https://github.com/schemathesis/schemathesis/issues/934)
-   A helpful error message when an operation is not found during the
    direct schema access. [#812](https://github.com/schemathesis/schemathesis/issues/812)
-   `--dry-run` CLI option. When applied, Schemathesis won't send any
    data to the server and won't perform any response checks. [#963](https://github.com/schemathesis/schemathesis/issues/963)
-   A better error message when the API schema contains an invalid
    regular expression syntax. [#1003](https://github.com/schemathesis/schemathesis/issues/1003)

### :wrench: Changed

-   Open API parameters parsing to unblock supporting multiple media
    types per operation. Their definitions aren't converted to JSON
    Schema equivalents right away but deferred instead and stored as-is.
-   Missing `required: true` in path parameters definition is now
    automatically enforced if schema validation is disabled. According
    to the Open API spec, the `required` keyword value should be `true`
    for path parameters. This change allows Schemathesis to generate
    test cases even for endpoints containing optional path parameters
    (which is not compliant with the spec). [#941](https://github.com/schemathesis/schemathesis/issues/941)
-   Using `--auth` together with `--header` that sets the
    `Authorization` header causes a validation error. Before, the
    `--header` value was ignored in such cases, and the basic auth
    passed in `--auth` was used. [#911](https://github.com/schemathesis/schemathesis/issues/911)
-   When `hypothesis-jsonschema` fails to resolve recursive references,
    the test is skipped with an error message that indicates why it
    happens.
-   Shorter error messages when API operations have logical errors in
    their schema. For example, when the maximum is less than the
    minimum - `{"type": "integer", "minimum": 5, "maximum": 4}`.
-   If multiple non-check related failures happens during a test of a
    single API operation, they are displayed as is, instead of
    Hypothesis-level error messages about multiple found failures or
    flaky tests. [#975](https://github.com/schemathesis/schemathesis/issues/975)
-   Catch schema parsing errors, that are caused by YAML parsing.
-   The built-in test server now accepts `--operations` instead of
    `--endpoints`.
-   Display `Collected API operations` instead of `collected endpoints`
    in the CLI. [#869](https://github.com/schemathesis/schemathesis/issues/869)
-   `--skip-deprecated-endpoints` is renamed to
    `--skip-deprecated-operations`. [#869](https://github.com/schemathesis/schemathesis/issues/869)
-   Rename various internal API methods that contained `endpoint` in
    their names. [#869](https://github.com/schemathesis/schemathesis/issues/869)
-   Bump `hypothesis-jsonschema` version to `0.19.0`. This version
    improves the handling of unsupported regular expression syntax and
    can generate data for a subset of schemas containing such regular
    expressions.
-   Schemathesis doesn't stop testing on errors during schema parsing.
    These errors are handled the same way as other errors during the
    testing process. It allows Schemathesis to test API operations with
    valid definitions and report problematic operations instead of
    failing the whole run. [#999](https://github.com/schemathesis/schemathesis/issues/999)

### :bug: Fixed

-   Allow generating requests without payload if the schema does not
    require it. [#916](https://github.com/schemathesis/schemathesis/issues/916)
-   Allow sending `null` as request payload if the schema expects it. [#919](https://github.com/schemathesis/schemathesis/issues/919)
-   CLI failure if the tested operation is
    `GET` and has payload examples. [#925](https://github.com/schemathesis/schemathesis/issues/925)
-   Excessive reference inlining that leads to out-of-memory for large
    schemas with deep references. [#945](https://github.com/schemathesis/schemathesis/issues/945), [#671](https://github.com/schemathesis/schemathesis/issues/671)
-   `--exitfirst` CLI option trims the progress bar output when a
    failure occurs. [#951](https://github.com/schemathesis/schemathesis/issues/951)
-   Internal error if filling missing explicit examples led to
    `Unsatisfiable` errors. [#904](https://github.com/schemathesis/schemathesis/issues/904)
-   Do not suggest to disable schema validation if it is already
    disabled. [#914](https://github.com/schemathesis/schemathesis/issues/914)
-   Skip explicit examples generation if this phase is disabled via
    config. [#905](https://github.com/schemathesis/schemathesis/issues/905)
-   `Unsatisfiable` error in stateful testing caused by all API
    operations having inbound links. [#965](https://github.com/schemathesis/schemathesis/issues/965), [#822](https://github.com/schemathesis/schemathesis/issues/822)
-   A possibility to override `APIStateMachine.step`. [#970](https://github.com/schemathesis/schemathesis/issues/970)
-   `TypeError` on nullable parameters during Open API specific
    serialization. [#980](https://github.com/schemathesis/schemathesis/issues/980)
-   Invalid types in `x-examples`. [#982](https://github.com/schemathesis/schemathesis/issues/982)
-   CLI crash on schemas with operation names longer than the current
    terminal width. [#990](https://github.com/schemathesis/schemathesis/issues/990)
-   Handling of API operations that contain reserved characters in their
    paths. [#992](https://github.com/schemathesis/schemathesis/issues/992)
-   CLI execution stops on errors during example generation. [#994](https://github.com/schemathesis/schemathesis/issues/994)
-   Fill missing properties in incomplete explicit examples for non-body
    parameters. [#1007](https://github.com/schemathesis/schemathesis/issues/1007)

### :wastebasket: Deprecated

-   `HookContext.endpoint`. Use `HookContext.operation` instead.
-   `Case.endpoint`. Use `Case.operation` instead.

### :racing_car: Performance

-   Use compiled versions of Open API spec validators.
-   Decrease CLI memory usage. [#987](https://github.com/schemathesis/schemathesis/issues/987)
-   Various improvements relevant to processing of API operation
    definitions. It gives ~20% improvement on large schemas with many
    references.

### :fire: Removed

-   `Case.form_data`. Use `Case.body` instead.
-   `Endpoint.form_data`. Use `Endpoint.body` instead.
-   `before_generate_form_data` hook. Use `before_generate_body`
    instead.
-   Deprecated stateful testing integration from our `pytest` plugin.

> [!NOTE]
> This release features multiple backward-incompatible changes. The
> first one is removing `form_data` and hooks related to it -all payload
> related actions can be done via `body` and its hooks. The second one
> involves renaming the so-called "endpoint" to "operation". The main
> reason for this is to generalize terminology and make it applicable to
> GraphQL schemas, as all Schemathesis internals are more suited to work
> with semantically different API operations rather than with endpoints
> that are often connected with URLs and HTTP methods. It brings the
> possibility to reuse the same concepts for Open API and GraphQL - in
> the future, unit tests will cover individual API operations in
> GraphQL, rather than everything available under the same "endpoint".

## [2.8.6](https://github.com/schemathesis/schemathesis/compare/v2.8.5...v2.8.6) - 2022-03-29

### :rocket: Added

-   Support for Werkzeug\>=2.1.0. [#1410](https://github.com/schemathesis/schemathesis/issues/1410)

## [2.8.5](https://github.com/schemathesis/schemathesis/compare/v2.8.4...v2.8.5) - 2020-12-15

### :rocket: Added

-   `auto` variant for the `--workers` CLI option that automatically
    detects the number of available CPU cores to run tests on. [#917](https://github.com/schemathesis/schemathesis/issues/917)

## [2.8.4](https://github.com/schemathesis/schemathesis/compare/v2.8.3...v2.8.4) - 2020-11-27

### :bug: Fixed

-   Use `--request-tls-verify` during schema loading as well. [#897](https://github.com/schemathesis/schemathesis/issues/897)

## [2.8.3](https://github.com/schemathesis/schemathesis/compare/v2.8.2...v2.8.3) - 2020-11-27

### :rocket: Added

-   Display failed response payload in the error output for the `pytest`
    plugin. [#895](https://github.com/schemathesis/schemathesis/issues/895)

### :wrench: Changed

-   In pytest plugin output, Schemathesis error classes use the
    `CheckFailed` name. Before, they had
    not readable "internal" names.
-   Hypothesis falsifying examples. The code does not include `Case`
    attributes with default values to improve readability. [#886](https://github.com/schemathesis/schemathesis/issues/886)

## [2.8.2](https://github.com/schemathesis/schemathesis/compare/v2.8.1...v2.8.2) - 2020-11-25

### :bug: Fixed

-   Internal error in CLI, when the `base_url` is an invalid IPv6. [#890](https://github.com/schemathesis/schemathesis/issues/890)
-   Internal error in CLI, when a malformed regex is passed to `-E` /
    `-M` / `-T` / `-O` CLI options. [#889](https://github.com/schemathesis/schemathesis/issues/889)

## [2.8.1](https://github.com/schemathesis/schemathesis/compare/v2.8.0...v2.8.1) - 2020-11-24

### :rocket: Added

-   `--force-schema-version` CLI option to force Schemathesis to use the
    specific Open API spec version when parsing the schema. [#876](https://github.com/schemathesis/schemathesis/issues/876)

### :wrench: Changed

-   The `content_type_conformance` check now raises a well-formed error
    message when encounters a malformed media type value. [#877](https://github.com/schemathesis/schemathesis/issues/877)

### :bug: Fixed

-   Internal error during verifying explicit examples if an example has
    no `value` key. [#882](https://github.com/schemathesis/schemathesis/issues/882)

## [2.8.0](https://github.com/schemathesis/schemathesis/compare/v2.7.7...v2.8.0) - 2020-11-24

### :rocket: Added

-   `--request-tls-verify` CLI option, that controls whether
    Schemathesis verifies the server's TLS certificate. You can also
    pass the path to a CA_BUNDLE file for private certs. [#830](https://github.com/schemathesis/schemathesis/issues/830)

### :wrench: Changed

-   In CLI, if an endpoint contains an invalid schema, show a message
    about the `--validate-schema` CLI option. [#855](https://github.com/schemathesis/schemathesis/issues/855)

### :bug: Fixed

-   Handling of 204 responses in the `response_schema_conformance`
    check. Before, all responses were required to have the
    `Content-Type` header. [#844](https://github.com/schemathesis/schemathesis/issues/844)
-   Catch `OverflowError` when an invalid regex is passed to `-E` / `-M`
    / `-T` / `-O` CLI options. [#870](https://github.com/schemathesis/schemathesis/issues/870)
-   Internal error in CLI, when the schema location is an invalid IPv6. [#872](https://github.com/schemathesis/schemathesis/issues/872)
-   Collecting Open API links behind references via CLI. [#874](https://github.com/schemathesis/schemathesis/issues/874)

### :wastebasket: Deprecated

-   Using of `Case.form_data` and `Endpoint.form_data`. In the `3.0`
    release, you'll need to use relevant `body` attributes instead. This
    change includes deprecation of the `before_generate_form_data` hook,
    use `before_generate_body` instead. The reason for this is the
    upcoming unification of parameter handling and their serialization.
-   `--stateful-recursion-limit`. It will be removed in `3.0` as a part
    of removing the old stateful testing approach. This parameter is
    no-op.

## [2.7.7](https://github.com/schemathesis/schemathesis/compare/v2.7.6...v2.7.7) - 2020-11-13

### :bug: Fixed

-   Missed `headers` in `Endpoint.partial_deepcopy`.

## [2.7.6](https://github.com/schemathesis/schemathesis/compare/v2.7.5...v2.7.6) - 2020-11-12

### :rocket: Added

-   An option to set data generation methods. At the moment, it includes
    only "positive", which means that Schemathesis will generate data
    that matches the schema.

### :bug: Fixed

-   Pinned dependency on `attrs` that caused an error on fresh
    installations. [#858](https://github.com/schemathesis/schemathesis/issues/858)

## [2.7.5](https://github.com/schemathesis/schemathesis/compare/v2.7.4...v2.7.5) - 2020-11-09

### :bug: Fixed

-   Invalid keyword in code samples that Schemathesis suggests to run to
    reproduce errors. [#851](https://github.com/schemathesis/schemathesis/issues/851)

## [2.7.4](https://github.com/schemathesis/schemathesis/compare/v2.7.3...v2.7.4) - 2020-11-07

### :rocket: Added

-   New `relative_path` property for `BeforeExecution` and
    `AfterExecution` events. It represents an operation path as it is in
    the schema definition.

## [2.7.3](https://github.com/schemathesis/schemathesis/compare/v2.7.2...v2.7.3) - 2020-11-05

### :bug: Fixed

-   Internal error on malformed JSON when the `response_conformance`
    check is used. [#832](https://github.com/schemathesis/schemathesis/issues/832)

## [2.7.2](https://github.com/schemathesis/schemathesis/compare/v2.7.1...v2.7.2) - 2020-11-05

### :rocket: Added

-   Shortcut for response validation when Schemathesis's data generation
    is not used. [#485](https://github.com/schemathesis/schemathesis/issues/485)

### :wrench: Changed

-   Improve the error message when the application can not be loaded
    from the value passed to the `--app` command-line option. [#836](https://github.com/schemathesis/schemathesis/issues/836)
-   Security definitions are now serialized as other parameters. At the
    moment, it means that the generated values will be coerced to
    strings, which is a no-op. However, types of security definitions
    might be affected by the "Negative testing" feature in the future.
    Therefore this change is mostly for future-compatibility. [#841](https://github.com/schemathesis/schemathesis/issues/841)

### :bug: Fixed

-   Internal error when a "header" / "cookie" parameter were not coerced
    to a string before filtration. [#839](https://github.com/schemathesis/schemathesis/issues/839)

## [2.7.1](https://github.com/schemathesis/schemathesis/compare/v2.7.0...v2.7.1) - 2020-10-22

### :bug: Fixed

-   Adding new Open API links via the `add_link` method, when the
    related PathItem contains a reference. [#824](https://github.com/schemathesis/schemathesis/issues/824)

## [2.7.0](https://github.com/schemathesis/schemathesis/compare/v2.6.1...v2.7.0) - 2020-10-21

### :rocket: Added

-   New approach to stateful testing, based on the Hypothesis's
    `RuleBasedStateMachine`. [#737](https://github.com/schemathesis/schemathesis/issues/737)
-   `Case.validate_response` accepts the new `additional_checks`
    argument. It provides a way to execute additional checks in addition
    to existing ones.

### :wrench: Changed

-   The `response_schema_conformance` and `content_type_conformance`
    checks fail unconditionally if the input response has no
    `Content-Type` header. [#816](https://github.com/schemathesis/schemathesis/issues/816)

### :bug: Fixed

-   Failure reproduction code missing values that were explicitly passed
    to `call_*` methods during testing. [#814](https://github.com/schemathesis/schemathesis/issues/814)

### :wastebasket: Deprecated

-   Using `stateful=Stateful.links` in schema loaders and `parametrize`.
    Use `schema.as_state_machine().TestCase` instead. The old approach
    to stateful testing will be removed in `3.0`. See the
    `Stateful testing` section of our documentation for more
    information.

## [2.6.1](https://github.com/schemathesis/schemathesis/compare/v2.6.0...v2.6.1) - 2020-10-19

### :rocket: Added

-   New method `as_curl_command` added to the `Case` class. [#689](https://github.com/schemathesis/schemathesis/issues/689)

## [2.6.0](https://github.com/schemathesis/schemathesis/compare/v2.5.1...v2.6.0) - 2020-10-06

### :rocket: Added

-   Support for passing Hypothesis strategies to tests created with
    `schema.parametrize` by using `schema.given` decorator. [#768](https://github.com/schemathesis/schemathesis/issues/768)
-   Support for PEP561. [#748](https://github.com/schemathesis/schemathesis/issues/748)
-   Shortcut for calling & validation. [#738](https://github.com/schemathesis/schemathesis/issues/738)
-   New hook to pre-commit, `rstcheck`, as well as updates to
    documentation based on rstcheck. [#734](https://github.com/schemathesis/schemathesis/issues/734)
-   New check for maximum response time and corresponding CLI option
    `--max-response-time`. [#716](https://github.com/schemathesis/schemathesis/issues/716)
-   New `response_headers_conformance` check that verifies the presence
    of all headers defined for a response. [#742](https://github.com/schemathesis/schemathesis/issues/742)
-   New field with information about executed checks in cassettes. [#702](https://github.com/schemathesis/schemathesis/issues/702)
-   New `port` parameter added to `from_uri()` method. [#706](https://github.com/schemathesis/schemathesis/issues/706)
-   A code snippet to reproduce a failed check when running Python
    tests. [#793](https://github.com/schemathesis/schemathesis/issues/793)
-   Python 3.9 support. [#731](https://github.com/schemathesis/schemathesis/issues/731)
-   Ability to skip deprecated endpoints with
    `--skip-deprecated-endpoints` CLI option and
    `skip_deprecated_operations=True` argument to schema loaders. [#715](https://github.com/schemathesis/schemathesis/issues/715)

### :bug: Fixed

-   `User-Agent` header overriding the passed one. [#757](https://github.com/schemathesis/schemathesis/issues/757)
-   Default `User-Agent` header in `Case.call`. [#717](https://github.com/schemathesis/schemathesis/issues/717)
-   Status of individual interactions in VCR cassettes. Before this
    change, all statuses were taken from the overall test outcome,
    rather than from the check results for a particular response. [#695](https://github.com/schemathesis/schemathesis/issues/695)
-   Escaping header values in VCR cassettes. [#783](https://github.com/schemathesis/schemathesis/issues/783)
-   Escaping HTTP response message in VCR cassettes. [#788](https://github.com/schemathesis/schemathesis/issues/788)

### :wrench: Changed

-   `Case.as_requests_kwargs` and `Case.as_werkzeug_kwargs` now return
    the `User-Agent` header. This change also affects code snippets for
    failure reproduction - all snippets will include the `User-Agent`
    header.

### :racing_car: Performance

-   Speed up generation of `headers`, `cookies`, and `formData`
    parameters when their schemas do not define the `type` keyword. [#795](https://github.com/schemathesis/schemathesis/issues/795)

## [2.5.1](https://github.com/schemathesis/schemathesis/compare/v2.5.0...v2.5.1) - 2020-09-30

This release contains only documentation updates which are necessary to
upload to PyPI.

## [2.5.0](https://github.com/schemathesis/schemathesis/compare/v2.4.1...v2.5.0) - 2020-09-27

### :rocket: Added

-   Stateful testing via Open API links for the `pytest` runner. [#616](https://github.com/schemathesis/schemathesis/issues/616)
-   Support for GraphQL tests for the `pytest` runner. [#649](https://github.com/schemathesis/schemathesis/issues/649)

### :bug: Fixed

-   Progress percentage in the terminal output for "lazy" schemas. [#636](https://github.com/schemathesis/schemathesis/issues/636)

### :wrench: Changed

-   Check name is no longer displayed in the CLI output, since its
    verbose message is already displayed. This change also simplifies
    the internal structure of the runner events.
-   The `stateful` argument type in the `runner.prepare` is
    `Optional[Stateful]` instead of `Optional[str]`. Use
    `schemathesis.Stateful` enum.

## [2.4.1](https://github.com/schemathesis/schemathesis/compare/v2.4.0...v2.4.1) - 2020-09-17

### :wrench: Changed

-   Hide `Case.endpoint` from representation. Its representation
    decreases the usability of the pytest's output. [#719](https://github.com/schemathesis/schemathesis/issues/719)
-   Return registered functions from `register_target` and
    `register_check` decorators. [#721](https://github.com/schemathesis/schemathesis/issues/721)

### :bug: Fixed

-   Possible `IndexError` when a user-defined check raises an exception
    without a message. [#718](https://github.com/schemathesis/schemathesis/issues/718)

## [2.4.0](https://github.com/schemathesis/schemathesis/compare/v2.3.4...v2.4.0) - 2020-09-15

### :rocket: Added

-   Ability to register custom targets for targeted testing. [#686](https://github.com/schemathesis/schemathesis/issues/686)

### :wrench: Changed

-   The `AfterExecution` event now has `path` and `method` fields,
    similar to the `BeforeExecution` one. The goal is to make these
    events self-contained, which improves their usability.

## [2.3.4](https://github.com/schemathesis/schemathesis/compare/v2.3.3...v2.3.4) - 2020-09-11

### :wrench: Changed

-   The default Hypothesis's `deadline` setting for tests with
    `schema.parametrize` is set to 500 ms for consistency with the CLI
    behavior. [#705](https://github.com/schemathesis/schemathesis/issues/705)

### :bug: Fixed

-   Encoding error when writing a cassette on Windows. [#708](https://github.com/schemathesis/schemathesis/issues/708)

## [2.3.3](https://github.com/schemathesis/schemathesis/compare/v2.3.2...v2.3.3) - 2020-08-04

### :bug: Fixed

-   `KeyError` during the `content_type_conformance` check if the
    response has no `Content-Type` header. [#692](https://github.com/schemathesis/schemathesis/issues/692)

## [2.3.2](https://github.com/schemathesis/schemathesis/compare/v2.3.1...v2.3.2) - 2020-08-04

### :rocket: Added

-   Run checks conditionally.

## [2.3.1](https://github.com/schemathesis/schemathesis/compare/v2.3.0...v2.3.1) - 2020-07-28

### :bug: Fixed

-   `IndexError` when `examples` list is empty.

## [2.3.0](https://github.com/schemathesis/schemathesis/compare/v2.2.1...v2.3.0) - 2020-07-26

### :rocket: Added

-   Possibility to generate values for `in: formData` parameters that
    are non-bytes or contain non-bytes (e.g., inside an array). [#665](https://github.com/schemathesis/schemathesis/issues/665)

### :wrench: Changed

-   Error message for cases when a path parameter is in the template but
    is not defined in the parameters list or missing `required: true` in
    its definition. [#667](https://github.com/schemathesis/schemathesis/issues/667)
-   Bump minimum required `hypothesis-jsonschema` version to
    `0.17.0`. This allows Schemathesis to
    use the `custom_formats` argument in `from_schema` calls and avoid
    using its private API. [#684](https://github.com/schemathesis/schemathesis/issues/684)

### :bug: Fixed

-   `ValueError` during sending a request with test payload if the
    endpoint defines a parameter with `type: array` and `in: formData`. [#661](https://github.com/schemathesis/schemathesis/issues/661)
-   `KeyError` while processing a schema with nullable parameters and
    `in: body`. [#660](https://github.com/schemathesis/schemathesis/issues/660)
-   `StopIteration` during `requestBody` processing if it has empty
    "content" value. [#673](https://github.com/schemathesis/schemathesis/issues/673)
-   `AttributeError` during generation of "multipart/form-data"
    parameters that have no "type" defined. [#675](https://github.com/schemathesis/schemathesis/issues/675)
-   Support for properties named "$ref" in object schemas. Previously,
    it was causing `TypeError`. [#672](https://github.com/schemathesis/schemathesis/issues/672)
-   Generating illegal Unicode surrogates in the path. [#668](https://github.com/schemathesis/schemathesis/issues/668)
-   Invalid development dependency on `graphql-server-core` package. [#658](https://github.com/schemathesis/schemathesis/issues/658)

## [2.2.1](https://github.com/schemathesis/schemathesis/compare/v2.2.0...v2.2.1) - 2020-07-22

### :bug: Fixed

-   Possible `UnicodeEncodeError` during generation of `Authorization`
    header values for endpoints with `basic` security scheme. [#656](https://github.com/schemathesis/schemathesis/issues/656)

## [2.2.0](https://github.com/schemathesis/schemathesis/compare/v2.1.0...v2.2.0) - 2020-07-14

### :rocket: Added

-   `schemathesis.graphql.from_dict` loader allows you to use GraphQL
    schemas represented as a dictionary for testing.
-   `before_load_schema` hook for GraphQL schemas.

### :bug: Fixed

-   Serialization of non-string parameters. [#651](https://github.com/schemathesis/schemathesis/issues/651)

## [2.1.0](https://github.com/schemathesis/schemathesis/compare/v2.0.0...v2.1.0) - 2020-07-06

### :rocket: Added

-   Support for property-level examples. [#467](https://github.com/schemathesis/schemathesis/issues/467)

### :bug: Fixed

-   Content-type conformance check for cases when Open API 3.0 schemas
    contain "default" response definitions. [#641](https://github.com/schemathesis/schemathesis/issues/641)
-   Handling of multipart requests for Open API 3.0 schemas. [#640](https://github.com/schemathesis/schemathesis/issues/640)
-   Sending non-file form fields in multipart requests. [#647](https://github.com/schemathesis/schemathesis/issues/647)

### :fire: Removed

-   Deprecated `skip_validation` argument to `HookDispatcher.apply`.
-   Deprecated `_accepts_context` internal function.

## [2.0.0](https://github.com/schemathesis/schemathesis/compare/v1.10.0...v2.0.0) - 2020-07-01

### :wrench: Changed

-   **BREAKING**. Base URL handling. `base_url` now is treated as one
    with a base path included. You should pass a full base URL now
    instead:

``` bash
schemathesis run --base-url=http://127.0.0.1:8080/api/v2 ...
```

This value will override `basePath` / `servers[0].url` defined in your
schema if you use Open API 2.0 / 3.0 respectively. Previously if you
pass a base URL like the one above, it was concatenated with the base
path defined in the schema, which leads to a lack of ability to redefine
the base path. [#511](https://github.com/schemathesis/schemathesis/issues/511)

### :bug: Fixed

-   Show the correct URL in CLI progress when the base URL is
    overridden, including the path part. [#511](https://github.com/schemathesis/schemathesis/issues/511)
-   Construct valid URL when overriding base URL with base path. [#511](https://github.com/schemathesis/schemathesis/issues/511)

**Example**:

``` bash
Base URL in the schema         : http://0.0.0.0:8081/api/v1
`--base-url` value in CLI      : http://0.0.0.0:8081/api/v2
Full URLs before this change   : http://0.0.0.0:8081/api/v2/api/v1/users/  # INVALID!
Full URLs after this change    : http://0.0.0.0:8081/api/v2/users/         # VALID!
```

### :fire: Removed

-   Support for hooks without `context`
    argument in the first position.
-   Hooks registration by name and function. Use `register` decorators
    instead. For more details, see the "Customization" section in our
    documentation.
-   `BaseSchema.with_hook` and `BaseSchema.register_hook`. Use
    `BaseSchema.hooks.apply` and `BaseSchema.hooks.register` instead.

## [1.10.0](https://github.com/schemathesis/schemathesis/compare/v1.9.1...v1.10.0) - 2020-06-28

### :rocket: Added

-   `loaders.from_asgi` supports making calls to ASGI-compliant
    application (For example: FastAPI). [#521](https://github.com/schemathesis/schemathesis/issues/521)
-   Support for GraphQL strategies.

### :bug: Fixed

-   Passing custom headers to schema loader for WSGI / ASGI apps. [#631](https://github.com/schemathesis/schemathesis/issues/631)

## [1.9.1](https://github.com/schemathesis/schemathesis/compare/v1.9.0...v1.9.1) - 2020-06-21

### :bug: Fixed

-   Schema validation error on schemas containing numeric values in
    scientific notation without a dot. [#629](https://github.com/schemathesis/schemathesis/issues/629)

## [1.9.0](https://github.com/schemathesis/schemathesis/compare/v1.8.0...v1.9.0) - 2020-06-20

### :rocket: Added

-   Pass the original case's response to the `add_case` hook.
-   Support for multiple examples with OpenAPI `examples`. [#589](https://github.com/schemathesis/schemathesis/issues/589)
-   `--verbosity` CLI option to minimize the error output. [#598](https://github.com/schemathesis/schemathesis/issues/598)
-   Allow registering function-level hooks without passing their name as
    the first argument to `apply`. [#618](https://github.com/schemathesis/schemathesis/issues/618)
-   Support for hook usage via `LazySchema` / `from_pytest_fixture`. [#617](https://github.com/schemathesis/schemathesis/issues/617)

### :wrench: Changed

-   Tests with invalid schemas marked as errors, instead of failures. [#622](https://github.com/schemathesis/schemathesis/issues/622)

### :bug: Fixed

-   Crash during the generation of loosely-defined headers. [#621](https://github.com/schemathesis/schemathesis/issues/621)
-   Show exception information for test runs on invalid schemas with
    `--validate-schema=false` command-line option. Before, the output
    sections for invalid endpoints were empty. [#622](https://github.com/schemathesis/schemathesis/issues/622)

## [1.8.0](https://github.com/schemathesis/schemathesis/compare/v1.7.0...v1.8.0) - 2020-06-15

### :bug: Fixed

-   Tests with invalid schemas are marked as failed instead of passed
    when `hypothesis-jsonschema>=0.16` is installed. [#614](https://github.com/schemathesis/schemathesis/issues/614)
-   `KeyError` during creating an endpoint strategy if it contains a
    reference. [#612](https://github.com/schemathesis/schemathesis/issues/612)

### :wrench: Changed

-   Require `hypothesis-jsonschema>=0.16`. [#614](https://github.com/schemathesis/schemathesis/issues/614)
-   Pass original `InvalidSchema` text to `pytest.fail` call.

## [1.7.0](https://github.com/schemathesis/schemathesis/compare/v1.6.3...v1.7.0) - 2020-05-30

### :rocket: Added

-   Support for YAML files in references via HTTPS & HTTP schemas. [#600](https://github.com/schemathesis/schemathesis/issues/600)
-   Stateful testing support via `Open API links` syntax. [#548](https://github.com/schemathesis/schemathesis/issues/548)
-   New `add_case` hook. [#458](https://github.com/schemathesis/schemathesis/issues/458)
-   Support for parameter serialization formats in Open API 2 / 3. For
    example `pipeDelimited` or `deepObject`. [#599](https://github.com/schemathesis/schemathesis/issues/599)
-   Support serializing parameters with `application/json` content-type. [#594](https://github.com/schemathesis/schemathesis/issues/594)

### :wrench: Changed

-   The minimum required versions for `Hypothesis` and
    `hypothesis-jsonschema` are `5.15.0` and `0.11.1` respectively. The
    main reason is [this
    fix](https://github.com/HypothesisWorks/hypothesis/commit/4c7f3fbc55b294f13a503b2d2af0d3221fd37938)
    that is required for stability of Open API links feature when it is
    executed in multiple threads.

## [1.6.3](https://github.com/schemathesis/schemathesis/compare/v1.6.2...v1.6.3) - 2020-05-26

### :bug: Fixed

-   Support for a colon symbol (`:`) inside of a header value passed
    via CLI. [#596](https://github.com/schemathesis/schemathesis/issues/596)

## [1.6.2](https://github.com/schemathesis/schemathesis/compare/v1.6.1...v1.6.2) - 2020-05-15

### :bug: Fixed

-   Partially generated explicit examples are always valid and can be
    used in requests. [#582](https://github.com/schemathesis/schemathesis/issues/582)

## [1.6.1](https://github.com/schemathesis/schemathesis/compare/v1.6.0...v1.6.1) - 2020-05-13

### :wrench: Changed

-   Look at the current working directory when loading hooks for CLI. [#586](https://github.com/schemathesis/schemathesis/issues/586)

## [1.6.0](https://github.com/schemathesis/schemathesis/compare/v1.5.1...v1.6.0) - 2020-05-10

### :rocket: Added

-   New `before_add_examples` hook. [#571](https://github.com/schemathesis/schemathesis/issues/571)
-   New `after_init_cli_run_handlers` hook. [#575](https://github.com/schemathesis/schemathesis/issues/575)

### :bug: Fixed

-   Passing `workers_num` to `ThreadPoolRunner` leads to always using 2
    workers in this worker kind. [#579](https://github.com/schemathesis/schemathesis/issues/579)

## [1.5.1](https://github.com/schemathesis/schemathesis/compare/v1.5.0...v1.5.1) - 2020-05-08

### :bug: Fixed

-   Display proper headers in reproduction code when headers are
    overridden. [#566](https://github.com/schemathesis/schemathesis/issues/566)

## [1.5.0](https://github.com/schemathesis/schemathesis/compare/v1.4.0...v1.5.0) - 2020-05-06

### :rocket: Added

-   Display a suggestion to disable schema validation on schema loading
    errors in CLI. [#531](https://github.com/schemathesis/schemathesis/issues/531)
-   Filtration of endpoints by `operationId` via `operation_id`
    parameter to `schema.parametrize` or `-O` command-line option. [#546](https://github.com/schemathesis/schemathesis/issues/546)
-   Generation of security-related parameters. They are taken from
    `securityDefinitions` / `securitySchemes` and injected to the
    generated data. It supports generating API keys in headers or query
    parameters and generating data for HTTP authentication schemes. [#540](https://github.com/schemathesis/schemathesis/issues/540)

### :bug: Fixed

-   Overriding header values in CLI and runner when headers provided
    explicitly clash with ones defined in the schema. [#559](https://github.com/schemathesis/schemathesis/issues/559)
-   Nested references resolving in `response_schema_conformance` check. [#562](https://github.com/schemathesis/schemathesis/issues/562)
-   Nullable parameters handling when they are behind a reference. [#542](https://github.com/schemathesis/schemathesis/issues/542)

## [1.4.0](https://github.com/schemathesis/schemathesis/compare/v1.3.4...v1.4.0) - 2020-05-03

### :rocket: Added

-   `context` argument for hook functions to provide an additional
    context for hooks. A deprecation warning is emitted for hook
    functions that do not accept this argument.
-   A new hook system that allows generic hook dispatching. It comes
    with new hook locations. For more details, see the "Customization"
    section in our documentation.
-   New `before_process_path` hook.
-   Third-party compatibility fixups mechanism. Currently, there is one
    fixup for [FastAPI](https://github.com/tiangolo/fastapi). [#503](https://github.com/schemathesis/schemathesis/issues/503)

Deprecated

-   Hook functions that do not accept `context` as their first argument.
    They will become not be supported in Schemathesis 2.0.
-   Registering hooks by name and function. Use `register` decorators
    instead. For more details, see the "Customization" section in our
    documentation.
-   `BaseSchema.with_hook` and `BaseSchema.register_hook`. Use
    `BaseSchema.hooks.apply` and `BaseSchema.hooks.register` instead.

### :bug: Fixed

-   Add missing `validate_schema` argument to
    `loaders.from_pytest_fixture`.
-   Reference resolving during response schema conformance check. [#539](https://github.com/schemathesis/schemathesis/issues/539)

## [1.3.4](https://github.com/schemathesis/schemathesis/compare/v1.3.3...v1.3.4) - 2020-04-30

### :bug: Fixed

-   Validation of nullable properties in `response_schema_conformance`
    check introduced in `1.3.0`. [#542](https://github.com/schemathesis/schemathesis/issues/542)

## [1.3.3](https://github.com/schemathesis/schemathesis/compare/v1.3.2...v1.3.3) - 2020-04-29

### :wrench: Changed

-   Update `pytest-subtests` pin to `>=0.2.1,<1.0`. [#537](https://github.com/schemathesis/schemathesis/issues/537)

## [1.3.2](https://github.com/schemathesis/schemathesis/compare/v1.3.1...v1.3.2) - 2020-04-27

### :rocket: Added

-   Show exceptions if they happened during loading a WSGI application.
    Option `--show-errors-tracebacks` will display a full traceback.

## [1.3.1](https://github.com/schemathesis/schemathesis/compare/v1.3.0...v1.3.1) - 2020-04-27

### :bug: Fixed

-   Packaging issue

## [1.3.0](https://github.com/schemathesis/schemathesis/compare/v1.2.0...v1.3.0) - 2020-04-27

### :rocket: Added

-   Storing network logs with `--store-network-log=<filename.yaml>`. The
    stored cassettes are based on the [VCR
    format](https://relishapp.com/vcr/vcr/v/5-1-0/docs/cassettes/cassette-format)
    and contain extra information from the Schemathesis internals. [#379](https://github.com/schemathesis/schemathesis/issues/379)
-   Replaying of cassettes stored in VCR format. [#519](https://github.com/schemathesis/schemathesis/issues/519)
-   Targeted property-based testing in CLI and runner. It only supports
    the `response_time` target at the moment. [#104](https://github.com/schemathesis/schemathesis/issues/104)
-   Export CLI test results to JUnit.xml with
    `--junit-xml=<filename.xml>`. [#427](https://github.com/schemathesis/schemathesis/issues/427)

### :bug: Fixed

-   Code samples for schemas where `body` is defined as
    `{"type": "string"}`. [#521](https://github.com/schemathesis/schemathesis/issues/521)
-   Showing error causes on internal `jsonschema` errors during input
    schema validation. [#513](https://github.com/schemathesis/schemathesis/issues/513)
-   Recursion error in `response_schema_conformance` check. Because of
    this change, `Endpoint.definition` contains a definition where
    references are not resolved. In this way, it makes it possible to
    avoid recursion errors in `jsonschema` validation. [#468](https://github.com/schemathesis/schemathesis/issues/468)

### :wrench: Changed

-   Added indentation & section name to the `SUMMARY` CLI block.
-   Use C-extension for YAML loading when it is possible. It can cause
    more than 10x speedup on schema parsing. Do not show Click's
    "Aborted!" message when an error occurs during CLI schema loading.
-   Add a help message to the CLI output when an internal exception
    happens. [#529](https://github.com/schemathesis/schemathesis/issues/529)

## [1.2.0](https://github.com/schemathesis/schemathesis/compare/v1.1.2...v1.2.0) - 2020-04-15

### :rocket: Added

-   Per-test hooks for modification of data generation strategies. [#492](https://github.com/schemathesis/schemathesis/issues/492)
-   Support for `x-example` vendor extension in Open API 2.0. [#504](https://github.com/schemathesis/schemathesis/issues/504)
-   Sanity validation for the input schema & loader in `runner.prepare`. [#499](https://github.com/schemathesis/schemathesis/issues/499)

## [1.1.2](https://github.com/schemathesis/schemathesis/compare/v1.1.1...v1.1.2) - 2020-04-14

### :bug: Fixed

-   Support for custom loaders in `runner`. Now all built-in loaders are
    supported as an argument to `runner.prepare`. [#496](https://github.com/schemathesis/schemathesis/issues/496)
-   `from_wsgi` loader accepts custom keyword arguments that will be
    passed to `client.get` when accessing the schema. [#497](https://github.com/schemathesis/schemathesis/issues/497)

## [1.1.1](https://github.com/schemathesis/schemathesis/compare/v1.1.0...v1.1.1) - 2020-04-12

### :bug: Fixed

-   Mistakenly applied Open API -\> JSON Schema Draft 7 conversion. It
    should be Draft 4. [#489](https://github.com/schemathesis/schemathesis/issues/489)
-   Using wrong validator in `response_schema_conformance` check. It
    should be Draft 4 validator. [#468](https://github.com/schemathesis/schemathesis/issues/468)

## [1.1.0](https://github.com/schemathesis/schemathesis/compare/v1.0.5...v1.1.0) - 2020-04-08

### :bug: Fixed

-   Response schema check for recursive schemas. [#468](https://github.com/schemathesis/schemathesis/issues/468)

### :wrench: Changed

-   App loading in `runner`. Now it accepts application as an importable
    string, rather than an instance. It is done to make it possible to
    execute a runner in a subprocess. Otherwise, apps can't be easily
    serialized and transferred into another process.
-   Runner events structure. All data in events is static from now.
    There are no references to `BaseSchema`, `Endpoint` or similar
    objects that may calculate data dynamically. This is done to make
    events serializable and not tied to Python object, which decouples
    any `runner` consumer from implementation details. It will help make
    `runner` usable in more cases (e.g., web application) since events
    can be serialized to JSON and used in any environment. Another
    related change is that Python exceptions are not propagated
    anymore - they are replaced with the `InternalError` event that
    should be handled accordingly.

## [1.0.5](https://github.com/schemathesis/schemathesis/compare/v1.0.4...v1.0.5) - 2020-04-03

### :bug: Fixed

-   Open API 3. Handling of endpoints that contain `multipart/form-data`
    media types. Previously only file upload endpoints were working
    correctly. [#473](https://github.com/schemathesis/schemathesis/issues/473)

## [1.0.4](https://github.com/schemathesis/schemathesis/compare/v1.0.3...v1.0.4) - 2020-04-03

### :bug: Fixed

-   `OpenApi30.get_content_types` behavior, introduced in
    [8aeee1a](https://github.com/schemathesis/schemathesis/commit/8aeee1ab2c6c97d94272dde4790f5efac3951aed). [#469](https://github.com/schemathesis/schemathesis/issues/469)

## [1.0.3](https://github.com/schemathesis/schemathesis/compare/v1.0.2...v1.0.3) - 2020-04-03

### :bug: Fixed

-   Precedence of `produces` keywords for Swagger 2.0 schemas. Now,
    operation-level `produces` overrides schema-level `produces` as
    specified in the specification. [#463](https://github.com/schemathesis/schemathesis/issues/463)
-   Content-type conformance check for Open API 3.0 schemas. [#461](https://github.com/schemathesis/schemathesis/issues/461)
-   Pytest 5.4 warning for test functions without parametrization. [#451](https://github.com/schemathesis/schemathesis/issues/451)

## [1.0.2](https://github.com/schemathesis/schemathesis/compare/v1.0.1...v1.0.2) - 2020-04-02

### :bug: Fixed

-   Handling of fields in `paths` that are not operations, but allowed
    by the Open API spec. [#457](https://github.com/schemathesis/schemathesis/issues/457)
-   Pytest 5.4 warning about deprecated `Node` initialization usage. [#451](https://github.com/schemathesis/schemathesis/issues/451)

## [1.0.1](https://github.com/schemathesis/schemathesis/compare/v1.0.0...v1.0.1) - 2020-04-01

### :bug: Fixed

-   Processing of explicit examples in Open API 3.0 when there are
    multiple parameters in the same location (e.g. `path`) contain
    `example` value. They are properly combined now. [#450](https://github.com/schemathesis/schemathesis/issues/450)

## [1.0.0](https://github.com/schemathesis/schemathesis/compare/v0.28.0...v1.0.0) - 2020-03-31

### :wrench: Changed

-   Move processing of `runner` parameters to `runner.prepare`. This
    change will provide better code reuse since all users of `runner`
    (e.g., if you extended it in your project) need some kind of input
    parameters handling, which was implemented only in Schemathesis CLI.
    It is not backward-compatible. If you didn't use `runner` directly,
    then this change should not have a visible effect on your use-case.

## [0.28.0](https://github.com/schemathesis/schemathesis/compare/v0.27.0...v0.28.0) - 2020-03-31

### :bug: Fixed

-   Handling of schemas that use `x-*` custom properties. [#448](https://github.com/schemathesis/schemathesis/issues/448)

### :fire: Removed

-   Deprecated `runner.execute`. Use `runner.prepare` instead.

## [0.27.0](https://github.com/schemathesis/schemathesis/compare/v0.26.1...v0.27.0) - 2020-03-31

Deprecated

-   `runner.execute` should not be used, since `runner.prepare` provides
    a more flexible interface to test execution.

### :fire: Removed

-   Deprecated `Parametrizer` class. Use `schemathesis.from_path` as a
    replacement for `Parametrizer.from_path`.

## [0.26.1](https://github.com/schemathesis/schemathesis/compare/v0.26.0...v0.26.1) - 2020-03-24

### :bug: Fixed

-   Limit recursion depth while resolving JSON schema to handle
    recursion without breaking. [#435](https://github.com/schemathesis/schemathesis/issues/435)

## [0.26.0](https://github.com/schemathesis/schemathesis/compare/v0.25.1...v0.26.0) - 2020-03-19

### :bug: Fixed

-   Filter problematic path template variables containing `"/"`, or
    `"%2F"` url encoded. [#440](https://github.com/schemathesis/schemathesis/issues/440)
-   Filter invalid empty `""` path template variables. [#439](https://github.com/schemathesis/schemathesis/issues/439)
-   Typo in a help message in the CLI output. [#436](https://github.com/schemathesis/schemathesis/issues/436)

## [0.25.1](https://github.com/schemathesis/schemathesis/compare/v0.25.0...v0.25.1) - 2020-03-09

### :wrench: Changed

-   Allow `werkzeug` \>= 1.0.0. [#433](https://github.com/schemathesis/schemathesis/issues/433)

## [0.25.0](https://github.com/schemathesis/schemathesis/compare/v0.24.5...v0.25.0) - 2020-02-27

### :wrench: Changed

-   Handling of explicit examples from schemas. Now, if there are
    examples for multiple locations (e.g., for body and query) then they
    will be combined into a single example. [#424](https://github.com/schemathesis/schemathesis/issues/424)

## [0.24.5](https://github.com/schemathesis/schemathesis/compare/v0.24.4...v0.24.5) - 2020-02-26

### :bug: Fixed

-   Error during `pytest` collection on objects with custom
    `__getattr__` method and therefore pass `is_schemathesis` check. [#429](https://github.com/schemathesis/schemathesis/issues/429)

## [0.24.4](https://github.com/schemathesis/schemathesis/compare/v0.24.3...v0.24.4) - 2020-02-22

### :bug: Fixed

-   Resolving references when the schema is loaded from a file on
    Windows. [#418](https://github.com/schemathesis/schemathesis/issues/418)

## [0.24.3](https://github.com/schemathesis/schemathesis/compare/v0.24.2...v0.24.3) - 2020-02-10

### :bug: Fixed

-   Not copied `validate_schema` parameter in `BaseSchema.parametrize`.
    Regression after implementing [#383](https://github.com/schemathesis/schemathesis/issues/383)
-   Missing `app`, `location` and `hooks` parameters in schema when used
    with `BaseSchema.parametrize`. [#416](https://github.com/schemathesis/schemathesis/issues/416)

## [0.24.2](https://github.com/schemathesis/schemathesis/compare/v0.24.1...v0.24.2) - 2020-02-09

### :bug: Fixed

-   Crash on invalid regular expressions in `method`, `endpoint` and
    `tag` CLI options. [#403](https://github.com/schemathesis/schemathesis/issues/403)
-   Crash on a non-latin-1 encodable value in the `auth` CLI option. [#404](https://github.com/schemathesis/schemathesis/issues/404)
-   Crash on an invalid value in the `header` CLI option. [#405](https://github.com/schemathesis/schemathesis/issues/405)
-   Crash on some invalid URLs in the `schema` CLI option. [#406](https://github.com/schemathesis/schemathesis/issues/406)
-   Validation of `--request-timeout` parameter. [#407](https://github.com/schemathesis/schemathesis/issues/407)
-   Crash with `--hypothesis-deadline=0` CLI option. [#410](https://github.com/schemathesis/schemathesis/issues/410)
-   Crash with `--hypothesis-max-examples=0` CLI option. [#412](https://github.com/schemathesis/schemathesis/issues/412)

## [0.24.1](https://github.com/schemathesis/schemathesis/compare/v0.24.0...v0.24.1) - 2020-02-08

### :bug: Fixed

-   CLI crash on Windows and Python \< 3.8 when the schema path contains
    characters unrepresentable at the OS level. [#400](https://github.com/schemathesis/schemathesis/issues/400)

## [0.24.0](https://github.com/schemathesis/schemathesis/compare/v0.23.7...v0.24.0) - 2020-02-07

### :rocket: Added

-   Support for testing of examples in Parameter & Media Type objects in
    Open API 3.0. [#394](https://github.com/schemathesis/schemathesis/issues/394)
-   `--show-error-tracebacks` CLI option to display errors' tracebacks
    in the output. [#391](https://github.com/schemathesis/schemathesis/issues/391)
-   Support for schema behind auth. [#115](https://github.com/schemathesis/schemathesis/issues/115)

### :wrench: Changed

-   Schemas with GET endpoints accepting body are allowed now if schema
    validation is disabled (via `--validate-schema=false` for example).
    The use-case is for tools like ElasticSearch that use GET requests
    with non-empty bodies. [#383](https://github.com/schemathesis/schemathesis/issues/383)

### :bug: Fixed

-   CLI crash when an explicit example is specified in the endpoint
    definition. [#386](https://github.com/schemathesis/schemathesis/issues/386)

## [0.23.7](https://github.com/schemathesis/schemathesis/compare/v0.23.6...v0.23.7) - 2020-01-30

### :rocket: Added

-   `-x`/`--exitfirst` CLI option to exit after the first failed test. [#378](https://github.com/schemathesis/schemathesis/issues/378)

### :bug: Fixed

-   Handling examples of parameters in Open API 3.0. [#381](https://github.com/schemathesis/schemathesis/issues/381)

## [0.23.6](https://github.com/schemathesis/schemathesis/compare/v0.23.5...v0.23.6) - 2020-01-28

### :rocket: Added

-   `all` variant for `--checks` CLI option to use all available checks. [#374](https://github.com/schemathesis/schemathesis/issues/374)

### :wrench: Changed

-   Use built-in `importlib.metadata` on Python 3.8. [#376](https://github.com/schemathesis/schemathesis/issues/376)

## [0.23.5](https://github.com/schemathesis/schemathesis/compare/v0.23.4...v0.23.5) - 2020-01-24

### :bug: Fixed

-   Generation of invalid values in `Case.cookies`. [#371](https://github.com/schemathesis/schemathesis/issues/371)

## [0.23.4](https://github.com/schemathesis/schemathesis/compare/v0.23.3...v0.23.4) - 2020-01-22

### :bug: Fixed

-   Converting `exclusiveMinimum` & `exclusiveMaximum` fields to JSON
    Schema. [#367](https://github.com/schemathesis/schemathesis/issues/367)

## [0.23.3](https://github.com/schemathesis/schemathesis/compare/v0.23.2...v0.23.3) - 2020-01-21

### :bug: Fixed

-   Filter out surrogate pairs from the query string.

## [0.23.2](https://github.com/schemathesis/schemathesis/compare/v0.23.1...v0.23.2) - 2020-01-16

### :bug: Fixed

-   Prevent `KeyError` when the response does not have the
    "Content-Type" header. [#365](https://github.com/schemathesis/schemathesis/issues/365)

## [0.23.1](https://github.com/schemathesis/schemathesis/compare/v0.23.0...v0.23.1) - 2020-01-15

### :bug: Fixed

-   Dockerfile entrypoint was not working as per docs. [#361](https://github.com/schemathesis/schemathesis/issues/361)

## [0.23.0](https://github.com/schemathesis/schemathesis/compare/v0.22.0...v0.23.0) - 2020-01-15

### :rocket: Added

-   Hooks for strategy modification. [#313](https://github.com/schemathesis/schemathesis/issues/313)
-   Input schema validation. Use `--validate-schema=false` to disable it
    in CLI and `validate_schema=False` argument in loaders. [#110](https://github.com/schemathesis/schemathesis/issues/110)

## [0.22.0](https://github.com/schemathesis/schemathesis/compare/v0.21.0...v0.22.0) - 2020-01-11

### :rocket: Added

-   Show multiple found failures in the CLI output. [#266](https://github.com/schemathesis/schemathesis/issues/266) & [#207](https://github.com/schemathesis/schemathesis/issues/207)
-   Raise a proper exception when the given schema is invalid. [#308](https://github.com/schemathesis/schemathesis/issues/308)
-   Support for `None` as a value for `--hypothesis-deadline`. [#349](https://github.com/schemathesis/schemathesis/issues/349)

### :bug: Fixed

-   Handling binary request payloads in `Case.call`. [#350](https://github.com/schemathesis/schemathesis/issues/350)
-   Type of the second argument to all built-in checks set to proper
    `Case` instead of `TestResult`. The error was didn't affect built-in
    checks since both `Case` and `TestResult` had `endpoint` attribute,
    and only it was used. However, this fix is not backward-compatible
    with 3rd party checks.

## [0.21.0](https://github.com/schemathesis/schemathesis/compare/v0.20.5...v0.21.0) - 2019-12-20

### :rocket: Added

-   Support for AioHTTP applications in CLI. [#329](https://github.com/schemathesis/schemathesis/issues/329)

## [0.20.5](https://github.com/schemathesis/schemathesis/compare/v0.20.4...v0.20.5) - 2019-12-18

### :bug: Fixed

-   Compatibility with the latest release of `hypothesis-jsonschema` and
    setting its minimal required version to `0.9.13`. [#338](https://github.com/schemathesis/schemathesis/issues/338)

## [0.20.4](https://github.com/schemathesis/schemathesis/compare/v0.20.3...v0.20.4) - 2019-12-17

### :bug: Fixed

-   Handling `nullable` attribute in Open API schemas. [#335](https://github.com/schemathesis/schemathesis/issues/335)

## [0.20.3](https://github.com/schemathesis/schemathesis/compare/v0.20.2...v0.20.3) - 2019-12-17

### :bug: Fixed

-   Usage of the response status code conformance check with old
    `requests` version. [#330](https://github.com/schemathesis/schemathesis/issues/330)

## [0.20.2](https://github.com/schemathesis/schemathesis/compare/v0.20.1...v0.20.2) - 2019-12-14

### :bug: Fixed

-   Response schema conformance check for Open API 3.0. [#332](https://github.com/schemathesis/schemathesis/issues/332)

## [0.20.1](https://github.com/schemathesis/schemathesis/compare/v0.20.0...v0.20.1) - 2019-12-13

### :rocket: Added

-   Support for response code ranges. [#330](https://github.com/schemathesis/schemathesis/issues/330)

## [0.20.0](https://github.com/schemathesis/schemathesis/compare/v0.19.1...v0.20.0) - 2019-12-12

### :rocket: Added

-   WSGI apps support. [#31](https://github.com/schemathesis/schemathesis/issues/31)
-   `Case.validate_response` for running built-in checks against app's
    response. [#319](https://github.com/schemathesis/schemathesis/issues/319)

### :wrench: Changed

-   Checks receive `Case` instance as a second argument instead of
    `TestResult`. This was done for making checks usable in Python tests
    via `Case.validate_response`. Endpoint and schema are accessible via
    `case.endpoint` and `case.endpoint.schema`.

## [0.19.1](https://github.com/schemathesis/schemathesis/compare/v0.19.0...v0.19.1) - 2019-12-11

### :bug: Fixed

-   Compatibility with Hypothesis \>= 4.53.2. [#322](https://github.com/schemathesis/schemathesis/issues/322)

## [0.19.0](https://github.com/schemathesis/schemathesis/compare/v0.18.1...v0.19.0) - 2019-12-02

### :rocket: Added

-   Concurrent test execution in CLI / runner. [#91](https://github.com/schemathesis/schemathesis/issues/91)
-   update importlib_metadata pin to `^1.1`. [#315](https://github.com/schemathesis/schemathesis/issues/315)

## [0.18.1](https://github.com/schemathesis/schemathesis/compare/v0.18.0...v0.18.1) - 2019-11-28

### :bug: Fixed

-   Validation of the `base-url` CLI parameter. [#311](https://github.com/schemathesis/schemathesis/issues/311)

## [0.18.0](https://github.com/schemathesis/schemathesis/compare/v0.17.0...v0.18.0) - 2019-11-27

### :rocket: Added

-   Resolving references in `PathItem` objects. [#301](https://github.com/schemathesis/schemathesis/issues/301)

### :bug: Fixed

-   Resolving of relative paths in schemas. [#303](https://github.com/schemathesis/schemathesis/issues/303)
-   Loading string dates as `datetime.date` objects in YAML loader. [#305](https://github.com/schemathesis/schemathesis/issues/305)

## [0.17.0](https://github.com/schemathesis/schemathesis/compare/v0.16.0...v0.17.0) - 2019-11-21

### :rocket: Added

-   Resolving references that point to different files. [#294](https://github.com/schemathesis/schemathesis/issues/294)

### :wrench: Changed

-   Keyboard interrupt is now handled during the CLI run, and the
    summary is displayed in the output. [#295](https://github.com/schemathesis/schemathesis/issues/295)

## [0.16.0](https://github.com/schemathesis/schemathesis/compare/v0.15.0...v0.16.0) - 2019-11-19

### :rocket: Added

-   Display RNG seed in the CLI output to allow test reproducing. [#267](https://github.com/schemathesis/schemathesis/issues/267)
-   Allow specifying seed in CLI.
-   Ability to pass custom kwargs to the `requests.get` call in
    `loaders.from_uri`.

### :wrench: Changed

-   Refactor case generation strategies: strategy is not used to
    generate empty value. [#253](https://github.com/schemathesis/schemathesis/issues/253)
-   Improved error message for invalid path parameter declaration. [#255](https://github.com/schemathesis/schemathesis/issues/255)

### :bug: Fixed

-   Pytest fixture parametrization via `pytest_generate_tests`. [#280](https://github.com/schemathesis/schemathesis/issues/280)
-   Support for tests defined as methods. [#282](https://github.com/schemathesis/schemathesis/issues/282)
-   Unclosed `requests.Session` on calling `Case.call` without passing a
    session explicitly. [#286](https://github.com/schemathesis/schemathesis/issues/286)

## [0.15.0](https://github.com/schemathesis/schemathesis/compare/v0.14.0...v0.15.0) - 2019-11-15

### :rocket: Added

-   Support for OpenAPI 3.0 server variables (base_path). [#40](https://github.com/schemathesis/schemathesis/issues/40)
-   Support for `format: byte`. [#254](https://github.com/schemathesis/schemathesis/issues/254)
-   Response schema conformance check in CLI / Runner. [#256](https://github.com/schemathesis/schemathesis/issues/256)
-   Docker image for CLI. [#268](https://github.com/schemathesis/schemathesis/issues/268)
-   Pre-run hooks for CLI. [#147](https://github.com/schemathesis/schemathesis/issues/147)
-   A way to register custom checks for CLI via
    `schemathesis.register_check`. [#270](https://github.com/schemathesis/schemathesis/issues/270)

### :bug: Fixed

-   Not encoded path parameters. [#272](https://github.com/schemathesis/schemathesis/issues/272)

### :wrench: Changed

-   Verbose messages are displayed in the CLI on failed checks. [#261](https://github.com/schemathesis/schemathesis/issues/261)

## [0.14.0](https://github.com/schemathesis/schemathesis/compare/v0.13.2...v0.14.0) - 2019-11-09

### :rocket: Added

-   CLI: Support file paths in the `schema` argument. [#119](https://github.com/schemathesis/schemathesis/issues/119)
-   Checks to verify response status & content type in CLI / Runner. [#101](https://github.com/schemathesis/schemathesis/issues/101)

### :bug: Fixed

-   Custom base URL handling in CLI / Runner. [#248](https://github.com/schemathesis/schemathesis/issues/248)

### :wrench: Changed

-   Raise an error if the schema has a body for GET requests. [#218](https://github.com/schemathesis/schemathesis/issues/218)
-   Method names are case insensitive during direct schema access. [#246](https://github.com/schemathesis/schemathesis/issues/246)

## [0.13.2](https://github.com/schemathesis/schemathesis/compare/v0.13.1...v0.13.2) - 2019-11-05

### :bug: Fixed

-   `IndexError` when Hypothesis found inconsistent test results during
    the test execution in the runner. [#236](https://github.com/schemathesis/schemathesis/issues/236)

## [0.13.1](https://github.com/schemathesis/schemathesis/compare/v0.13.0...v0.13.1) - 2019-11-05

### :rocket: Added

-   Support for binary format [#197](https://github.com/schemathesis/schemathesis/issues/197)

### :bug: Fixed

-   Error that happens when there are no success checks in the statistic
    in CLI. [#237](https://github.com/schemathesis/schemathesis/issues/237)

## [0.13.0](https://github.com/schemathesis/schemathesis/compare/v0.12.2...v0.13.0) - 2019-11-03

### :rocket: Added

-   An option to configure request timeout for CLI / Runner. [#204](https://github.com/schemathesis/schemathesis/issues/204)
-   A help snippet to reproduce errors caught by Schemathesis. [#206](https://github.com/schemathesis/schemathesis/issues/206)
-   Total running time to the CLI output. [#181](https://github.com/schemathesis/schemathesis/issues/181)
-   Summary line in the CLI output with the number of passed / failed /
    errored endpoint tests. [#209](https://github.com/schemathesis/schemathesis/issues/209)
-   Extra information to the CLI output: schema address, spec version,
    and base URL. [#188](https://github.com/schemathesis/schemathesis/issues/188)

### :bug: Fixed

-   Compatibility with Hypothesis 4.42.4+ . [#212](https://github.com/schemathesis/schemathesis/issues/212)
-   Display flaky errors only in the "ERRORS" section and improve CLI
    output. [#215](https://github.com/schemathesis/schemathesis/issues/215)
-   Handling `formData` parameters in `Case.call`. [#196](https://github.com/schemathesis/schemathesis/issues/196)
-   Handling cookies in `Case.call`. [#211](https://github.com/schemathesis/schemathesis/issues/211)

### :wrench: Changed

-   More readable falsifying examples output. [#127](https://github.com/schemathesis/schemathesis/issues/127)
-   Show exceptions in a separate section of the CLI output. [#203](https://github.com/schemathesis/schemathesis/issues/203)
-   Error message for cases when it is not possible to satisfy schema
    parameters. It should be more clear now. [#216](https://github.com/schemathesis/schemathesis/issues/216)
-   Do not stop on schema errors related to a single endpoint. [#139](https://github.com/schemathesis/schemathesis/issues/139)
-   Display a proper error message when the schema is not available in
    CLI / Runner. [#214](https://github.com/schemathesis/schemathesis/issues/214)

## [0.12.2](https://github.com/schemathesis/schemathesis/compare/v0.12.1...v0.12.2) - 2019-10-30

### :bug: Fixed

-   Wrong handling of the `base_url` parameter in runner and `Case.call`
    if it has a trailing slash. [#194](https://github.com/schemathesis/schemathesis/issues/194) and [#199](https://github.com/schemathesis/schemathesis/issues/199)
-   Do not send any payload with GET requests. [#200](https://github.com/schemathesis/schemathesis/issues/200)

## [0.12.1](https://github.com/schemathesis/schemathesis/compare/v0.12.0...v0.12.1) - 2019-10-28

### :bug: Fixed

-   Handling for errors other than `AssertionError` and
    `HypothesisException` in the runner. [#189](https://github.com/schemathesis/schemathesis/issues/189)
-   CLI failing on the case when there are tests, but no checks were
    performed. [#191](https://github.com/schemathesis/schemathesis/issues/191)

### :wrench: Changed

-   Display the "SUMMARY" section in the CLI output for empty test
    suites.

## [0.12.0](https://github.com/schemathesis/schemathesis/compare/v0.11.0...v0.12.0) - 2019-10-28

### :rocket: Added

-   Display progress during the CLI run. [#125](https://github.com/schemathesis/schemathesis/issues/125)

### :bug: Fixed

-   Test server-generated wrong schema when the `endpoints` option is
    passed via CLI. [#173](https://github.com/schemathesis/schemathesis/issues/173)
-   Error message if the schema is not found in CLI. [#172](https://github.com/schemathesis/schemathesis/issues/172)

### :wrench: Changed

-   Continue running tests on hypothesis error. [#137](https://github.com/schemathesis/schemathesis/issues/137)

## [0.11.0](https://github.com/schemathesis/schemathesis/compare/v0.10.0...v0.11.0) - 2019-10-22

### :rocket: Added

-   LazySchema accepts filters. [#149](https://github.com/schemathesis/schemathesis/issues/149)
-   Ability to register strategies for custom string formats. [#94](https://github.com/schemathesis/schemathesis/issues/94)
-   Generator-based events in the `runner` module to improve control
    over the execution flow.
-   Filtration by tags. [#134](https://github.com/schemathesis/schemathesis/issues/134)

### :wrench: Changed

-   Base URL in schema instances could be reused when it is defined
    during creation. Now on, the `base_url` argument in `Case.call` is
    optional in such cases. [#153](https://github.com/schemathesis/schemathesis/issues/153)
-   Hypothesis deadline is set to 500ms by default. [#138](https://github.com/schemathesis/schemathesis/issues/138)
-   Hypothesis output is captured separately, without capturing the
    whole stdout during CLI run.
-   Disallow empty username in CLI `--auth` option.

### :bug: Fixed

-   User-agent during schema loading. [#144](https://github.com/schemathesis/schemathesis/issues/144)
-   Generation of invalid values in `Case.headers`. [#167](https://github.com/schemathesis/schemathesis/issues/167)

### :fire: Removed

-   Undocumented support for `file://` URI schema

## [0.10.0](https://github.com/schemathesis/schemathesis/compare/v0.9.0...v0.10.0) - 2019-10-14

### :rocket: Added

-   HTTP Digest Auth support. [#106](https://github.com/schemathesis/schemathesis/issues/106)
-   Support for Hypothesis settings in CLI & Runner. [#107](https://github.com/schemathesis/schemathesis/issues/107)
-   `Case.call` and `Case.as_requests_kwargs` convenience methods. [#109](https://github.com/schemathesis/schemathesis/issues/109)
-   Local development server. [#126](https://github.com/schemathesis/schemathesis/issues/126)

### :fire: Removed

-   Autogenerated `runner.StatsCollector.__repr__` to make Hypothesis
    output more readable.

## [0.9.0](https://github.com/schemathesis/schemathesis/compare/v0.8.1...v0.9.0) - 2019-10-09

### :rocket: Added

-   Test executor collects results of execution. [#29](https://github.com/schemathesis/schemathesis/issues/29)
-   CLI option `--base-url` for specifying base URL of API. [#118](https://github.com/schemathesis/schemathesis/issues/118)
-   Support for coroutine-based tests. [#121](https://github.com/schemathesis/schemathesis/issues/121)
-   User Agent to network requests in CLI & runner. [#130](https://github.com/schemathesis/schemathesis/issues/130)

### :wrench: Changed

-   CLI command `schemathesis run` prints result in a more readable way
    with a summary of passing checks.
-   Empty header names are forbidden for CLI.
-   Suppressed hypothesis exception about using `example`
    non-interactively. [#92](https://github.com/schemathesis/schemathesis/issues/92)

## [0.8.1](https://github.com/schemathesis/schemathesis/compare/v0.8.0...v0.8.1) - 2019-10-04

### :bug: Fixed

-   Wrap each test in `suppress` so the runner doesn't stop after the
    first test failure.

## [0.8.0](https://github.com/schemathesis/schemathesis/compare/v0.7.3...v0.8.0) - 2019-10-04

### :rocket: Added

-   CLI tool invoked by the `schemathesis` command. [#30](https://github.com/schemathesis/schemathesis/issues/30)
-   New arguments `api_options`, `loader_options` and `loader` for test
    executor. [#90](https://github.com/schemathesis/schemathesis/issues/90)
-   A mapping interface for schemas & convenience methods for direct
    strategy access. [#98](https://github.com/schemathesis/schemathesis/issues/98)

### :bug: Fixed

-   Runner stopping on the first falsifying example. [#99](https://github.com/schemathesis/schemathesis/issues/99)

## [0.7.3](https://github.com/schemathesis/schemathesis/compare/v0.7.2...v0.7.3) - 2019-09-30

### :bug: Fixed

-   Filtration in lazy loaders.

## [0.7.2](https://github.com/schemathesis/schemathesis/compare/v0.7.1...v0.7.2) - 2019-09-30

### :rocket: Added

-   Support for type "file" for Swagger 2.0. [#78](https://github.com/schemathesis/schemathesis/issues/78)
-   Support for filtering in loaders. [#75](https://github.com/schemathesis/schemathesis/issues/75)

### :bug: Fixed

-   Conflict for lazy schema filtering. [#64](https://github.com/schemathesis/schemathesis/issues/64)

## [0.7.1](https://github.com/schemathesis/schemathesis/compare/v0.7.0...v0.7.1) - 2019-09-27

### :rocket: Added

-   Support for `x-nullable` extension. [#45](https://github.com/schemathesis/schemathesis/issues/45)

## [0.7.0](https://github.com/schemathesis/schemathesis/compare/v0.6.0...v0.7.0) - 2019-09-26

### :rocket: Added

-   Support for the `cookie` parameter in OpenAPI 3.0 schemas. [#21](https://github.com/schemathesis/schemathesis/issues/21)
-   Support for the `formData` parameter in Swagger 2.0 schemas. [#6](https://github.com/schemathesis/schemathesis/issues/6)
-   Test executor. [#28](https://github.com/schemathesis/schemathesis/issues/28)

### :bug: Fixed

-   Using `hypothesis.settings` decorator with test functions created
    from `from_pytest_fixture` loader. [#69](https://github.com/schemathesis/schemathesis/issues/69)

## [0.6.0](https://github.com/schemathesis/schemathesis/compare/v0.5.0...v0.6.0) - 2019-09-24

### :rocket: Added

-   Parametrizing tests from a pytest fixture via `pytest-subtests`.
    [#58](https://github.com/schemathesis/schemathesis/issues/58)

### :wrench: Changed

-   Rename module `readers` to `loaders`.
-   Rename `parametrize` parameters. `filter_endpoint` to `endpoint` and
    `filter_method` to `method`.

### :fire: Removed

-   Substring match for method/endpoint filters. To avoid clashing with
    escaped chars in endpoints keys in schemas.

## [0.5.0](https://github.com/schemathesis/schemathesis/compare/v0.4.1...v0.5.0) - 2019-09-16

### :rocket: Added

-   Generating explicit examples from the schema. [#17](https://github.com/schemathesis/schemathesis/issues/17)

### :wrench: Changed

-   Schemas are loaded eagerly from now on. Using
    `schemathesis.from_uri` implies network calls.

Deprecated

-   Using `Parametrizer.from_{path,uri}` is deprecated, use
    `schemathesis.from_{path,uri}` instead.

### :bug: Fixed

-   Body resolving during test collection. [#55](https://github.com/schemathesis/schemathesis/issues/55)

## [0.4.1](https://github.com/schemathesis/schemathesis/compare/v0.4.0...v0.4.1) - 2019-09-11

### :bug: Fixed

-   Possibly unhandled exception during `hasattr` check in
    `is_schemathesis_test`.

## [0.4.0](https://github.com/schemathesis/schemathesis/compare/v0.3.0...v0.4.0) - 2019-09-10

### :bug: Fixed

-   Resolving all inner references in objects. [#34](https://github.com/schemathesis/schemathesis/issues/34)

### :wrench: Changed

-   `jsonschema.RefResolver` is now used for reference resolving. [#35](https://github.com/schemathesis/schemathesis/issues/35)

## [0.3.0](https://github.com/schemathesis/schemathesis/compare/v0.2.0...v0.3.0) - 2019-09-06

### :rocket: Added

-   `Parametrizer.from_uri` method to construct parametrizer instances
    from URIs. [#24](https://github.com/schemathesis/schemathesis/issues/24)

### :fire: Removed

-   Possibility to use `Parametrizer.parametrize` and custom
    `Parametrizer` kwargs for passing config options to
    `hypothesis.settings`. Use `hypothesis.settings` decorators on tests
    instead.

## [0.2.0](https://github.com/schemathesis/schemathesis/compare/v0.1.0...v0.2.0) - 2019-09-05

### :rocket: Added

-   Open API 3.0 support. [#10](https://github.com/schemathesis/schemathesis/issues/10)
-   "header" parameters. [#7](https://github.com/schemathesis/schemathesis/issues/7)

### :wrench: Changed

-   Handle errors during collection / executions as failures.
-   Use `re.search` for pattern matching in
    `filter_method`/`filter_endpoint` instead of `fnmatch`. [#18](https://github.com/schemathesis/schemathesis/issues/18)
-   `Case.body` contains properties from the target schema, without the
    extra level of nesting.

### :bug: Fixed

-   `KeyError` on collection when "basePath" is absent. [#16](https://github.com/schemathesis/schemathesis/issues/16)

## 0.1.0 - 2019-06-28

-   Initial public release
