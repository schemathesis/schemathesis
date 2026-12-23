from __future__ import annotations

from schemathesis.core.failures import (
    AcceptedNegativeData,
    AcceptServerError,
    ContentTypeServerError,
    CustomFailure,
    Failure,
    IgnoredAuth,
    MalformedJson,
    ResponseTimeExceeded,
    ServerError,
)
from schemathesis.graphql.checks import (
    GraphQLClientError,
    GraphQLDataMismatch,
    GraphQLSchemaViolation,
    GraphQLServerError,
    UnexpectedGraphQLResponse,
)
from schemathesis.grpc.checks import MalformedGrpcMessage, UndeclaredGrpcFields, UndecodableGrpcRequest
from schemathesis.openapi.checks import (
    AllowHeaderMismatch,
    ContentDeserializationError,
    DiscriminatorMismatch,
    EnsureResourceAvailability,
    JsonSchemaError,
    MalformedMediaType,
    MissingContentType,
    MissingHeaderNotRejected,
    MissingHeaders,
    ObjectLevelAuthorizationViolation,
    RejectedPositiveData,
    UndefinedContentType,
    UndefinedStatusCode,
    UnsupportedMethodResponse,
    UseAfterFree,
)
from schemathesis.soap.checks import MalformedSoapEnvelope, SoapSchemaViolation, UndeclaredSoapFault

# Built-in failure classes, ordered by code.
FAILURE_CLASSES: tuple[type[Failure], ...] = (
    ServerError,
    ContentTypeServerError,
    UndefinedStatusCode,
    MissingContentType,
    UndefinedContentType,
    MalformedMediaType,
    MissingHeaders,
    JsonSchemaError,
    MalformedJson,
    ContentDeserializationError,
    DiscriminatorMismatch,
    ResponseTimeExceeded,
    GraphQLServerError,
    GraphQLSchemaViolation,
    UnexpectedGraphQLResponse,
    GraphQLDataMismatch,
    MalformedGrpcMessage,
    UndeclaredGrpcFields,
    UndecodableGrpcRequest,
    MalformedSoapEnvelope,
    AcceptServerError,
    SoapSchemaViolation,
    UndeclaredSoapFault,
    AcceptedNegativeData,
    RejectedPositiveData,
    MissingHeaderNotRejected,
    UnsupportedMethodResponse,
    AllowHeaderMismatch,
    GraphQLClientError,
    UseAfterFree,
    EnsureResourceAvailability,
    IgnoredAuth,
    ObjectLevelAuthorizationViolation,
    CustomFailure,
)
_BY_CODE = {cls.code: cls for cls in FAILURE_CLASSES}


def get_failure_class(code: str) -> type[Failure] | None:
    return _BY_CODE.get(code)
