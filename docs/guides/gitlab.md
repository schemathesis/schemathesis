# GitLab Security Dashboard

Schemathesis writes GitLab's API fuzzing report, so its findings appear in merge requests and in the project's Vulnerability Report.

![GitLab Vulnerability Report listing Schemathesis findings by severity](../img/gitlab-vulnerability-report.png)

## Prerequisites

- GitLab Ultimate. Lower tiers keep the report file but show no findings.
- A container image of your API that a CI job can start as a service.

## Set up the pipeline

1. Add two jobs to `.gitlab-ci.yml`, with your image and schema URL:

    ```yaml
    api-fuzzing:
      stage: test
      image:
        name: schemathesis/schemathesis:stable
        entrypoint: [""]
      services:
        - name: your-api:latest
          alias: api
      script:
        - schemathesis run http://api:8080/openapi.json --wait-for-schema 60 --report-gitlab-path gl-api-fuzzing-report.json || [ $? -eq 1 ]
      artifacts:
        when: always
        paths: [gl-api-fuzzing-report.json, gl-api-fuzzing-report/]
        reports:
          api_fuzzing: gl-api-fuzzing-report.json

    api-fuzzing-gate:
      stage: test
      needs: [api-fuzzing]
      image:
        name: schemathesis/schemathesis:stable
        entrypoint: [""]
      script:
        - python -c "import json, sys; sys.exit(bool(json.load(open('gl-api-fuzzing-report.json'))['vulnerabilities']))"
    ```

    GitLab ignores security reports from failed jobs. `|| [ $? -eq 1 ]` lets `api-fuzzing` pass when Schemathesis finds failures (exit code `1`), and `api-fuzzing-gate`, which gets the report through `needs`, fails the pipeline instead. Any other exit code, such as a schema that does not load, still fails `api-fuzzing`.

2. Push to your default branch so the pipeline runs there. Merge requests compare their findings with that branch's latest report.

3. Open **Secure > Vulnerability report**. Each failing check on an operation is one vulnerability, with the request and response, a curl command that reproduces it, and a HAR file with the full exchange.

![A Schemathesis finding in GitLab with identifiers, the request and response, and the reproduction command](../img/gitlab-finding.png)

In a merge request, **Reports > Security scan** lists the findings the change adds and the ones it fixes:

![Merge request security report listing two findings fixed by the change](../img/gitlab-merge-request.png)

## With the pytest plugin

Enable the report in `schemathesis.toml`, run `pytest ... || [ $? -eq 1 ]` in `api-fuzzing`, and keep the same `artifacts` block and gate job:

```toml
[reports.gitlab]
path = "gl-api-fuzzing-report.json"
```

## Severity

`ignored_auth` (when the API accepts the request), `object_level_authorization` and `use_after_free` findings are `Critical` and include a CWE identifier. The first two also include an OWASP identifier. Other findings are `Unknown`.

## Troubleshooting

- **The Vulnerability Report stays empty.** `api-fuzzing` failed, so GitLab dropped its report. The job log shows why Schemathesis exited with a code other than `1`.
- **A merge request lists every finding as added.** The target branch has no report yet. Run the pipeline on that branch first.
- **The HAR link returns 404.** `gl-api-fuzzing-report/` is missing from `artifacts:paths`.

See [`--report-gitlab-path`](../reference/cli.md#-report-gitlab-path-filename) for where Schemathesis writes the HAR files.
