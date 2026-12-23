# Schemathesis Next to Other API Tools

Already testing your API with Postman, Pact, Spectral or a security scanner? Schemathesis generates requests from your OpenAPI, GraphQL, gRPC or SOAP schema and checks every response against it. It finds server errors, schema violations and accepted invalid data those tools leave out, so you run it next to them.

| Tool kind | Use it for | What Schemathesis finds |
|---|---|---|
| Hand-written API tests: [Postman](https://learning.postman.com/docs/tests-and-scripts/write-scripts/test-scripts/), [Bruno](https://github.com/usebruno/bruno), [REST Assured](https://github.com/rest-assured/rest-assured), [Karate](https://github.com/karatelabs/karate) | Exact business assertions on flows you know | Failures on inputs the test authors did not think of, including endpoints with no tests yet |
| Contract testing: [Pact](https://github.com/pact-foundation/pact-js) | Making sure a change does not break a specific consumer | Failures on valid and invalid inputs beyond what consumers send |
| Schema linting: [Spectral](https://github.com/stoplightio/spectral) | Style and correctness rules for the schema document | Places where the running API disagrees with the schema |
| Validation proxy: [Prism](https://github.com/stoplightio/prism) | Checking live traffic against the schema | Failures without any client traffic: Schemathesis sends its own requests |
| Security scanner: [OWASP ZAP](https://www.zaproxy.org/docs/docker/api-scan/) | Vulnerability classes such as injection | Crashes, responses that break the schema, invalid data the API accepts, and [broken object-level authorization](../guides/object-level-authorization.md) |

For example, Schemathesis found that vLLM's `POST /v1/messages` returned 500 when `stop_sequences` held more than four items ([issue](https://github.com/vllm-project/vllm/issues/52088)). More bugs it found in real projects are in the [trophy case](../reference/trophy-case.md).

## Try it on your API

```bash
uvx schemathesis run http://localhost:8000/openapi.json
```

Use a dev or staging environment: Schemathesis sends requests that create, change and delete data. Next, follow the [quick start](../quick-start.md) or add it to [CI](../guides/cicd.md).
