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


class SoapSchemaViolation(Failure):
    """Response message that does not match its type in the WSDL."""

    code = "ST122"
    checks = ("response_schema_conformance",)
    kind_title = "Response violates the WSDL schema"

    __slots__ = ("location",)

    def __init__(
        self, *, operation: str, location: str, message: str, title: str | None = None, case_id: str | None = None
    ) -> None:
        super().__init__(operation=operation, title=title, message=message, case_id=case_id, severity=Severity.MEDIUM)
        # Path of the first invalid element without prefixes and positions, empty for the whole body.
        self.location = location

    @property
    def _unique_key(self) -> str:
        return self.location
