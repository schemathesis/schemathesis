# Testing SOAP Services

Schemathesis tests SOAP 1.1 and 1.2 services described by WSDL 1.1: it generates request messages from the XML Schema types, sends them and checks the responses.

You need the `soap` extra (`schemathesis[soap]`). The official [Docker images](docker.md) include it.

## Testing a running service

Pass the URL of the WSDL:

```bash
uvx --from 'schemathesis[soap]' schemathesis run 'http://localhost:8080/orders?wsdl'
```

```
 ✅  Loaded specification from http://localhost:8080/orders?wsdl (in 0.17s)

     Base URL:         http://localhost:8080
     Specification:    SOAP
     Operations:       4 selected / 4 total
```

Operations are named after the service and the operation. To test one, pass `--include-name Orders.GetOrder`.

## Testing with a WSDL file

Pass the address of the service with `--url`:

```bash
uvx --from 'schemathesis[soap]' schemathesis run orders.wsdl --url http://localhost:8080/orders
```

If the WSDL declares services at several paths, leave the path out. `--url http://localhost:8080` replaces only the host of each declared address.

## Authentication

Send credentials as HTTP headers or with `--auth`:

```bash
uvx --from 'schemathesis[soap]' schemathesis run 'http://localhost:8080/orders?wsdl' \
    --header 'Authorization: Bearer token'
```

For a WS-Security login (`UsernameToken`), add it to `schemathesis.toml`:

```toml
[auth.ws_security]
username = "${USERNAME}"
password = "${PASSWORD}"
password_type = "digest"  # or "text", the default
```

The login is sent in every message, next to any HTTP credentials. `curl` commands and [pytest reports](crash-reproduction.md) leave it out, because services can refuse a login they have already seen. Use [`st replay`](crash-reproduction.md) to send a failing request again with a new one.

If the WSDL declares a SOAP header for credentials, set it in `schemathesis.toml`:

```toml
[parameters]
"body.$header.Session.token" = "${TOKEN}"
```

Credentials in SOAP messages are not masked in output and reports.

### Calls without credentials

To find operations that work without a login, turn on the [`ignored_auth`](../reference/checks.md#ignored_auth) check. It is off by default, because a WSDL usually does not say which operations are public:

```toml
[checks]
ignored_auth.enabled = true
```

The check repeats one accepted call of each operation without the login you configured with `Authorization`, `[auth.ws_security]` or an [auth provider](auth.md). A service that still accepts it fails the check:

```
- ST401 API accepts requests without authentication

    Expected a fault, 401 or 403 without credentials, got a regular response for `Orders.CancelOrder`
```

If the message itself carries the credentials, such as a session id, set them in an auth provider. The check does not recognize message values from `[parameters]` or other hooks as credentials.

Turn the check off for public operations:

```toml
[[operations]]
include-name = "Orders.GetVersion"
checks.ignored_auth.enabled = false
```

## Reading failures

A SOAP fault says who is responsible. `Server` and `Receiver` faults are server errors; `Client` and `Sender` faults mean the service refused the request:

```
- ST101 Server error

    SOAP fault `Server`: TypeError: object of type 'NoneType' has no len()
```

A raw database error, such as `SQLSTATE[42S22]` or `You have an error in your SQL syntax`, is a server error in any response.

Responses are also checked against the WSDL:

- [`ST120`](../reference/failures.md#st120): the response is not a valid SOAP envelope
- [`ST122`](../reference/failures.md#st122): the message does not match its XML Schema type

Allow an expected server fault by adding `500` to the default statuses in `schemathesis.toml`:

```toml
[[operations]]
include-name = "Orders.GetOrder"
checks.not_a_server_error.expected-statuses = ["2XX", "3XX", "4XX", 500]
```

## Services that accept invalid requests

Some requests break the types in the WSDL on purpose. Server errors they cause are always reported, with what is wrong in the request:

```
- ST101 Server error

    SOAP fault `Server`: OverflowError: id is too large

    The request does not match the WSDL:

    - /CancelOrder/id: value has to be less than or equal than 1000
```

Accepted requests are not reported, because most SOAP frameworks do not check requests against the WSDL by default.

If your service should reject them, turn on the [`negative_data_rejection`](../reference/checks.md#negative_data_rejection) check:

```toml
[checks]
negative_data_rejection.enabled = true
```

[`ST201`](../reference/failures.md#st201) then reports every accepted one:

```
- ST201 Schema-violating request accepted

    The service accepted a request that does not match the WSDL:

    - /CancelOrder/id: value has to be less than or equal than 1000
```

To send only valid requests, use `--mode positive`.

## Services that refuse other XML forms

The same text can be written in XML in several ways, such as `7`, `<![CDATA[7]]>` or `&#55;`. Some clients send these forms, and some services fail to read them.

To find such services, turn on the [`positive_data_acceptance`](../reference/checks.md#positive_data_acceptance) check. It is off by default, because the cause is often in the SOAP framework:

```toml
[checks]
positive_data_acceptance.enabled = true
```

When the service refuses a message in one of these forms, the check sends the same message in the usual form. [`ST202`](../reference/failures.md#st202) reports the service if it accepts that one:

```
- ST202 Schema-valid request rejected

    The service refused a message with text in CDATA sections, but accepted the same message in its usual form:

    SOAP fault `Client`: Cannot read the message
```

## Changing generated messages

Set values the service knows, such as an existing customer, in `schemathesis.toml`:

```toml
[[operations]]
include-name = "Orders.CreateOrder"
parameters = { "body.customer" = "C-1001", "body.item[*].@currency" = "EUR" }
```

Keys start with `body.` and name each element on the way to the value; `[*]` stands for every item of a repeated element:

| XML | Key |
|---|---|
| Child element `<customer>` | `customer` |
| Attribute `currency` | `@currency` |
| Text of an element with attributes | `$value` |
| SOAP headers | `$header` |
| Name of the type (`xsi:type`), if it is not the declared one | `@xsi:type` |

Use the global `[parameters]` table for a value that several operations take.

For values that depend on the rest of the message, write a [`map_body`](extending.md) hook. It receives the message as a dictionary with the same keys:

```python
import schemathesis


@schemathesis.hook.apply_to(name="Orders.CreateOrder")
def map_body(context, body):
    body["reference"] = f"{body['customer']}-1"
    return body
```

`None` sends an element with `xsi:nil="true"`, and a list sends a repeated element.

## Python and pytest

`schemathesis.soap.from_url` and `schemathesis.soap.from_path` load a service for use with `@schema.parametrize()`:

```python
import schemathesis

schema = schemathesis.soap.from_url("http://localhost:8080/orders?wsdl")


@schema.parametrize()
def test_api(case):
    case.call_and_validate()
```

For services in the same process, use [`from_wsgi` and `from_asgi`](../reference/python.md#soap).

## Current limitations

- Only the fuzzing and [stateful](../explanations/stateful.md) [phases](../explanations/data-generation.md#testing-phases) run.
- Operations with attachments are reported as errors and not tested.
- `use="encoded"` messages work only in rpc-style SOAP 1.1 operations.
- Optional elements and attributes of unsupported types are left out of requests and reported as [`unsupported_field`](../reference/warnings.md#unsupported_field) warnings.
- WS-Addressing headers are sent only if the WSDL declares them as SOAP headers, and WS-Security covers only the [login](#authentication), without signatures, encryption or timestamps. Add others with a [`requests` auth class](auth.md#third-party-authentication), which receives the whole envelope as `request.body`.
- [Fuzz dictionaries](fuzz-dictionary.md) do not apply. Set fixed values or use a `map_body` hook.
- [`before_load_schema`](extending.md) hooks cannot change a WSDL.
- WSDL 2.0 is not supported.
- The GitHub Action does not include the `soap` extra. Use a Docker image, `uvx --from 'schemathesis[soap]' schemathesis ...` or `pip install 'schemathesis[soap]'`.
