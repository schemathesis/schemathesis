from __future__ import annotations

import datetime
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

import harfile

from schemathesis.config import OutputConfig
from schemathesis.core.failures import Failure, Severity
from schemathesis.core.output import BINARY_PAYLOAD, decode_response_text, truncate_text
from schemathesis.core.output.sanitization import sanitize_headers, sanitize_url
from schemathesis.core.transforms import deepclone
from schemathesis.core.transport import Headers, Response
from schemathesis.core.version import SCHEMATHESIS_VERSION
from schemathesis.engine.recorder import Interaction, RecordedScenario
from schemathesis.reporting.har import add_har_entry

SCHEMA_VERSION = "15.0.7"
TOOL = {
    "id": "schemathesis",
    "name": "Schemathesis",
    "version": SCHEMATHESIS_VERSION,
    "vendor": {"name": "Schemathesis"},
    "url": "https://schemathesis.io",
}
# GitLab truncates longer descriptions and limits titles to 255 characters.
DESCRIPTION_LIMIT = 15000
NAME_LIMIT = 255
# Evidence must stay displayable; full payloads go to the HAR asset.
BODY_LIMIT = 8192
OWASP_IDENTIFIERS = {
    "API1:2023": (
        "API1:2023 Broken Object Level Authorization",
        "https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/",
    ),
    "API2:2023": (
        "API2:2023 Broken Authentication",
        "https://owasp.org/API-Security/editions/2023/en/0xa2-broken-authentication/",
    ),
}


def _identifier(kind: str, value: str) -> dict[str, str]:
    if kind == "cwe":
        return {
            "type": "cwe",
            "name": f"CWE-{value}",
            "value": value,
            "url": f"https://cwe.mitre.org/data/definitions/{value}.html",
        }
    known = OWASP_IDENTIFIERS.get(value) if kind == "owasp" else None
    if known is None:
        return {"type": kind, "name": value, "value": value}
    name, url = known
    return {"type": kind, "name": name, "value": value, "url": url}


def _timestamp(seconds: float) -> str:
    return datetime.datetime.fromtimestamp(seconds, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S")


@dataclass(slots=True)
class _Vulnerability:
    """Failures of one check at one location, merged as they arrive so repeats do not accumulate."""

    title: str
    summary: str
    code_sample: str
    interaction: Interaction
    severity: Severity
    # CWE / OWASP identifiers of every failure, in the order they were first seen.
    weaknesses: dict[tuple[str, str], None] = field(default_factory=dict)
    # Distinct failure texts, collected until they fill the description.
    texts: dict[str, None] = field(default_factory=dict)
    size: int = 0

    def add(self, failure: Failure) -> None:
        self.severity = min(self.severity, failure.severity)
        self.weaknesses.update(dict.fromkeys(failure.weaknesses))
        if self.size < DESCRIPTION_LIMIT:
            text = str(failure)[:DESCRIPTION_LIMIT]
            if text not in self.texts:
                self.texts[text] = None
                self.size += len(text) + 2


class GitLabReportWriter:
    """Collect check failures as GitLab security report vulnerabilities and write the report on close."""

    __slots__ = ("output", "config", "preserve_bytes", "start_time", "vulnerabilities", "scanned_resources")

    def __init__(self, output: Path, config: OutputConfig, *, preserve_bytes: bool, started_at: float) -> None:
        self.output = output
        self.config = config
        self.preserve_bytes = preserve_bytes
        self.start_time = _timestamp(started_at)
        # Keyed by method, path, param and check name.
        self.vulnerabilities: dict[tuple[str, str, str, str], _Vulnerability] = {}
        self.scanned_resources: dict[tuple[str, str], None] = {}

    def write(self, recorder: RecordedScenario) -> None:
        for case_id, interaction in recorder.interactions.items():
            case = recorder.cases[case_id].value
            # The method the case was sent with; the recorded request is the last redirect followed.
            method = case.method.upper()
            path = case.operation.full_path
            self.scanned_resources[(method, f"{_hostname(interaction.request.uri)}{path}")] = None
            for check in recorder.checks.get(case_id, []):
                info = check.failure_info
                if info is None:
                    continue
                failure = info.failure
                key = (method, path, case.operation.location_param, check.name)
                vulnerability = self.vulnerabilities.get(key)
                if vulnerability is None:
                    vulnerability = _Vulnerability(
                        title=failure.title,
                        summary=failure.message or failure.title,
                        code_sample=info.code_sample,
                        interaction=interaction,
                        severity=failure.severity,
                    )
                    self.vulnerabilities[key] = vulnerability
                vulnerability.add(failure)

    def close(self, *, completed: bool = True) -> None:
        assets_directory = self.output.with_suffix("")
        if assets_directory == self.output:
            assets_directory = self.output.with_name(f"{self.output.name}.assets")
        if self.vulnerabilities:
            assets_directory.mkdir(parents=True, exist_ok=True)
        vulnerabilities = []
        for key, vulnerability in self.vulnerabilities.items():
            identifier = str(uuid.uuid4())
            har_path = assets_directory / f"{identifier}.har"
            with harfile.open(har_path) as har:
                add_har_entry(har, vulnerability.interaction, self.config, self.preserve_bytes)
            vulnerabilities.append(self._vulnerability(identifier, key, vulnerability, _asset_url(har_path)))
        document = {
            "version": SCHEMA_VERSION,
            "scan": {
                "type": "api_fuzzing",
                "status": "success" if completed else "failure",
                "start_time": self.start_time,
                "end_time": _timestamp(time.time()),
                "analyzer": TOOL,
                "scanner": TOOL,
                "scanned_resources": [
                    {"method": method, "url": url, "type": "url"} for method, url in self.scanned_resources
                ],
            },
            "vulnerabilities": vulnerabilities,
        }
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

    def _vulnerability(
        self,
        identifier: str,
        key: tuple[str, str, str, str],
        vulnerability: _Vulnerability,
        asset_url: str | None,
    ) -> dict[str, object]:
        method, path, param, check = key
        result: dict[str, object] = {
            "id": identifier,
            "name": vulnerability.title[:NAME_LIMIT],
            "description": "\n\n".join(vulnerability.texts)[:DESCRIPTION_LIMIT],
            # Without a weakness the finding is a contract violation; GitLab's own fuzzer reports those as Unknown.
            "severity": vulnerability.severity.value.capitalize() if vulnerability.weaknesses else "Unknown",
            "identifiers": [
                {"type": "schemathesis_check", "name": check, "value": check},
                *(_identifier(kind, value) for kind, value in vulnerability.weaknesses),
            ],
            "location": {
                "hostname": _hostname(vulnerability.interaction.request.uri),
                "method": method,
                "path": path,
                "param": param,
            },
            "details": {
                "reproduce": {"type": "code", "name": "Reproduce", "lang": "shell", "value": vulnerability.code_sample}
            },
            "evidence": self._evidence(check, vulnerability),
        }
        if asset_url is not None:
            result["assets"] = [{"type": "http_session", "name": "HTTP session (HAR)", "url": asset_url}]
        return result

    def _evidence(self, check: str, vulnerability: _Vulnerability) -> dict[str, object]:
        request = vulnerability.interaction.request
        evidence: dict[str, object] = {
            "source": {"id": check, "name": vulnerability.title},
            "summary": vulnerability.summary,
            "request": {
                "method": request.method.upper(),
                "url": self._sanitize_url(request.uri),
                "headers": self._headers(request.headers),
                "body": _request_body(request.body),
            },
        }
        response = vulnerability.interaction.response
        if response is not None:
            evidence["response"] = {
                "status_code": response.status_code,
                "reason_phrase": response.message or "",
                "headers": self._headers(response.headers),
                "body": _response_body(response),
            }
        return evidence

    def _sanitize_url(self, url: str) -> str:
        if self.config.sanitization.enabled:
            return sanitize_url(url, config=self.config.sanitization)
        return url

    def _headers(self, headers: Headers) -> list[dict[str, str]]:
        if self.config.sanitization.enabled:
            headers = deepclone(headers)
            sanitize_headers(headers, config=self.config.sanitization)
        return [{"name": name, "value": value} for name, values in headers.items() for value in values]


def _request_body(body: bytes | None) -> str:
    if body is None:
        return ""
    try:
        return truncate_text(body.decode("utf-8"), BODY_LIMIT)
    except UnicodeDecodeError:
        return BINARY_PAYLOAD


def _response_body(response: Response) -> str:
    text = decode_response_text(response)
    if text is None:
        return BINARY_PAYLOAD
    return truncate_text(text, BODY_LIMIT)


def _hostname(uri: str) -> str:
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def _asset_url(path: Path) -> str | None:
    job_url = os.environ.get("CI_JOB_URL")
    project_directory = os.environ.get("CI_PROJECT_DIR")
    if not job_url or not project_directory:
        return None
    try:
        relative = path.resolve().relative_to(Path(project_directory).resolve())
    except ValueError:
        return None
    return f"{job_url}/artifacts/file/{quote(relative.as_posix())}"
