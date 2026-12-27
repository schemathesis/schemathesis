"""Error messages of databases in the responses of SOAP services."""

from __future__ import annotations

import html
import re
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from itertools import accumulate
from typing import TYPE_CHECKING

from schemathesis.core.output import truncate_text
from schemathesis.specs.soap.responses import MalformedEnvelope, read_message

if TYPE_CHECKING:
    from schemathesis.core.transport import Response

MAX_MESSAGE_LENGTH = 500
# Names and values from the request or the query.
_VALUE = ".{0,200}?"
_MISSING_NAME = f"(relation|column) {_VALUE} (does not exist)"
_BAD_SYNTAX = f'(syntax error at) (?:or near "{_VALUE}"|end of input)'
# Groups are the parts that are the same every time.
#
# A database can refuse a value because the request is wrong, e.g. a duplicate or a reference to a missing row.
# These messages are not listed. `SQLSTATE[...]` starts the text of an exception the service did not handle.
_ERROR = re.compile(
    "|".join(
        [
            r"(SQLSTATE\[\w{5}\])(?:: [^:]{1,100}: (\d+)| \[(\d+)\])?",
            # MySQL and MariaDB
            "(You have an error in your SQL syntax); check the manual",
            f"(Unknown column) '{_VALUE}' in '",
            rf"(Table) '[^'.]+\.{_VALUE}' (doesn't exist)",
            "(Deadlock found when trying to get lock)",
            "(Lock wait timeout exceeded); try restarting transaction",
            # PostgreSQL
            f"ERROR: +(?:{_MISSING_NAME}|{_BAD_SYNTAX}|(deadlock detected))",
            rf"(?:{_MISSING_NAME}|{_BAD_SYNTAX})\s+LINE \d+: ",
            "(current transaction is aborted), commands ignored until end of transaction block",
            # SQLite
            f'near "{_VALUE}": (syntax error)',
            '(unrecognized token): "',
            "(no such (?:table|column)): ",
            # SQL Server
            "(Incorrect syntax near) (?:the keyword )?'",
            "(Unclosed quotation mark after the character string) '",
            rf"(Invalid (?:object|column) name) '{_VALUE}'\.",
            rf"Transaction \(Process ID \d+\) was (deadlocked) on {_VALUE} resources with another process",
            # Oracle: a deadlock and the errors of the SQL parser
            r"(ORA-(?:00060|009\d\d|01756)): ",
        ]
    ),
    re.DOTALL,
)
# Constraints and required columns come from the database, unlike other names, which can repeat the request.
_DATABASE_NAME = re.compile(
    r"""constraint [`"']([\w.]+)|for key '([\w.]+)'|null value in column "(\w+)"|column '(\w+)' cannot be null""",
    re.IGNORECASE,
)
_TAG = re.compile("<[^<>]*>")


@dataclass(slots=True)
class DatabaseError:
    message: str
    # What tells this error apart from other database errors of the same operation.
    origin: str


def find_database_error(response: Response) -> DatabaseError | None:
    """The first error message of a database in a response, unless the request has the same text."""
    for text, match in _find_errors(response):
        if match.group() not in _sent_text(response):
            message = truncate_text(text[match.start() :].strip(), MAX_MESSAGE_LENGTH)
            name = _DATABASE_NAME.search(message)
            parts = [*match.groups(), *(name.groups() if name is not None else ())]
            return DatabaseError(message=message, origin=" ".join(part for part in parts if part))
    return None


# A run asks several times about the same response.
@lru_cache(maxsize=8)
def _find_errors(response: Response) -> list[tuple[str, re.Match[str]]]:
    """Error messages with the texts they are in."""
    message = read_message(response)
    if isinstance(message, MalformedEnvelope):
        parts = [html.unescape(part) for part in _TAG.split(response.content.decode(errors="replace"))]
        text = "".join(parts)
        ends = list(accumulate(map(len, parts)))
        # A tag inside the known part of an error only formats it, the next one starts other content.
        return [(text[: ends[bisect_left(ends, match.end())]], match) for match in _ERROR.finditer(text)]
    # Documentation and logs can have these messages among other text, so only the start of a text counts.
    texts = [(element.text or "").strip() for payload in message.payloads for element in payload.iter()]
    errors = [(text, match) for text in texts if (match := _ERROR.match(text))]
    if message.fault is not None:
        errors += [(message.fault.reason, match) for match in _ERROR.finditer(message.fault.reason)]
    return errors


def _sent_text(response: Response) -> str:
    body = response.request.body
    return html.unescape(body.decode(errors="replace") if isinstance(body, bytes) else str(body))
