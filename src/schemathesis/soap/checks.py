from __future__ import annotations

from schemathesis.core.failures import Failure, Severity


class MalformedSoapEnvelope(Failure):
    """Response that is not a well-formed SOAP envelope."""

    code = "ST120"
    checks = ("response_schema_conformance",)
    kind_title = "Response is not a valid SOAP envelope"

    __slots__ = ("rule",)

    def __init__(
        self, *, operation: str, rule: str, message: str, title: str | None = None, case_id: str | None = None
    ) -> None:
        super().__init__(operation=operation, title=title, message=message, case_id=case_id, severity=Severity.MEDIUM)
        # The rule the response breaks, e.g. `fault`.
        self.rule = rule

    @property
    def _unique_key(self) -> str:
        return self.rule
