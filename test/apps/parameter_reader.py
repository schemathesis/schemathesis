"""A second reader of the parameters in a sent request, independent of the code under test."""

import itertools
import re
from enum import IntEnum
from http.cookies import SimpleCookie
from urllib.parse import parse_qsl, unquote, urlsplit


class Reading(IntEnum):
    INVALID = 0
    # Servers disagree about the only reading that is valid.
    DISPUTED = 1
    VALID = 2


TRUE_WORDS = {"true", "1", "yes", "y", "on", "t"}
FALSE_WORDS = {"false", "0", "no", "n", "off", "f"}
INTEGER = re.compile(r"-?(0|[1-9]\d*)", re.ASCII)
NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?", re.ASCII)
LOOSE_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)
NOT_FINITE = {"nan", "inf", "-inf", "infinity", "-infinity"}
SEPARATORS = {
    "csv": ",",
    "ssv": " ",
    "tsv": "\t",
    "pipes": "|",
    "multi": ",",
    "pipeDelimited": "|",
    "spaceDelimited": " ",
}


class ReadSchema:
    """A schema as a server applies it to values read from text."""

    def __init__(self, raw, validator_class, components):
        self.raw = raw
        self.validator_class = validator_class
        self.components = components
        document = {**raw, "components": components} if isinstance(raw, dict) else raw
        self.validator = validator_class(document, validate_formats=True)
        self.children = {}

    def child(self, raw):
        key = repr(raw)
        if key not in self.children:
            self.children[key] = ReadSchema(raw, self.validator_class, self.components)
        return self.children[key]

    def is_valid(self, value):
        if isinstance(value, float) and (value != value or abs(value) == float("inf")):
            # A server that reads such text into a number accepts it when numbers are allowed.
            return self.validator.is_valid(1.5) or self.validator.is_valid(0)
        return self.validator.is_valid(value)

    def branches(self):
        """The schema itself, its references and combined subschemas."""
        found, queue, seen = [], [self.raw], set()
        while queue:
            raw = queue.pop()
            if not isinstance(raw, dict):
                continue
            reference = raw.get("$ref")
            if reference is not None and reference not in seen:
                seen.add(reference)
                target = self.components
                for part in reference.split("/")[2:]:
                    target = target[part]
                queue.append(target)
            found.append(raw)
            for keyword in ("anyOf", "oneOf", "allOf"):
                queue.extend(raw.get(keyword, []))
        return found

    def type_names(self):
        names = set()
        for raw in self.branches():
            declared = raw.get("type", [])
            names.update(declared if isinstance(declared, list) else [declared])
        return names

    def allows(self, container):
        keyword = {"array": "items", "object": "properties"}[container]
        return container in self.type_names() or any("type" not in raw and keyword in raw for raw in self.branches())

    def item_schemas(self):
        return [self.child(raw["items"]) for raw in self.branches() if "items" in raw] or [self.child({})]

    def members(self):
        return {name: raw for branch in self.branches() for name, raw in branch.get("properties", {}).items()}


def readings(text, schema, *, is_null_disputed=False):
    """Values a server may read from the text, each with whether servers agree on it."""
    yield text, True
    lowered = text.lower()
    if lowered == "null" or not text.strip():
        yield None, not is_null_disputed
    if lowered in TRUE_WORDS:
        yield True, True
    if lowered in FALSE_WORDS:
        yield False, True
    if INTEGER.fullmatch(text):
        yield int(text), True
        # Servers that keep numbers as doubles round past 2**53.
        if 2**53 < abs(int(text)) < 10**300:
            yield int(float(text)), True
    elif LOOSE_NUMBER.fullmatch(text) or lowered in NOT_FINITE:
        number = float(text)
        is_whole = number.is_integer()
        is_integer_only = "integer" in schema.type_names() and "number" not in schema.type_names()
        yield number, NUMBER.fullmatch(text) is not None and not (is_whole and is_integer_only)
        if is_whole:
            yield int(number), False


def read_scalar(text, schema, *, is_null_disputed=False):
    accepted = [
        agreed for value, agreed in readings(text, schema, is_null_disputed=is_null_disputed) if schema.is_valid(value)
    ]
    if not accepted:
        return Reading.INVALID
    return Reading.VALID if any(accepted) else Reading.DISPUTED


def read_container(texts, schemas, build, schema):
    """Whether some reading of every text gives a container the schema accepts."""
    choices = []
    for text, item_schema in zip(texts, schemas, strict=True):
        options = list(readings(text, item_schema))
        choices.append([option for option in options if item_schema.is_valid(option[0])] or options[:1])
    best = Reading.INVALID
    for choice in itertools.islice(itertools.product(*choices), 256):
        if schema.is_valid(build([value for value, _ in choice])):
            if all(agreed for _, agreed in choice):
                return Reading.VALID
            best = Reading.DISPUTED
    return best


def read_array(texts, schema):
    return max(read_container(texts, [item] * len(texts), list, schema) for item in schema.item_schemas())


def read_object(pairs, schema):
    members = schema.members()
    names = [name for name, _ in pairs]
    schemas = [schema.child(members.get(name, {})) for name in names]
    return read_container(
        [text for _, text in pairs], schemas, lambda values: dict(zip(names, values, strict=True)), schema
    )


def read_joined_array(text, separator, schema):
    if text == "":
        # A blank text is no items to some servers and one empty item to others.
        return max(read_array([], schema), read_array([""], schema))
    return read_array(text.split(separator), schema)


def read_joined_object(text, separator, schema, *, explode):
    parts = text.split(separator) if text else []
    if explode:
        pairs = [part.split("=", 1) for part in parts]
    else:
        pairs = [parts[index : index + 2] for index in range(0, len(parts), 2)]
    if any(len(pair) != 2 for pair in pairs):
        return Reading.INVALID
    return read_object(pairs, schema)


def read_query_object(definition, pairs, texts, schema, *, style, siblings):
    """Reading of an object sent as one query value per member, or None when it is sent as one text."""
    if style == "deepObject":
        prefix = definition["name"] + "["
        members = [(name[len(prefix) : -1], text) for name, text in pairs if name.startswith(prefix)]
        return read_object(members, schema) if members else None
    others = [(name, text) for name, text in pairs if name not in siblings]
    known = [(name, text) for name, text in others if name in schema.members()]
    if known:
        # Repeated members are read as their first or last; undeclared ones are read or ignored.
        return max(read_object(known, schema), read_object(known[::-1], schema), read_object(others, schema))
    if texts:
        # Members are sent under their own names, so this text is an extra parameter next to an object without members.
        lowest = Reading.INVALID if definition["required"] and not schema.is_valid({}) else Reading.DISPUTED
        return max(lowest, *(read_scalar(text, schema) for text in texts))
    if not definition["required"]:
        return Reading.VALID
    return Reading.DISPUTED if schema.is_valid({}) else Reading.INVALID


def sent_path_text(request, name, style, *, explode, separator):
    """The text of the last path segment without its style prefix, and the separator of its items."""
    text = unquote(urlsplit(request.url).path.rsplit("/", 1)[1])
    if style == "label" and text.startswith("."):
        return text[1:], "." if explode else separator
    if style == "matrix":
        marker = f";{name}="
        if text.startswith(marker):
            return text[len(marker) :], marker if explode else separator
        if text.startswith(";") and explode:
            return text[1:], ";"
    return (None if style in ("label", "matrix") else text), separator


def sent_cookie_texts(request, name):
    texts = []
    for part in request.headers.get("Cookie", "").split(";"):
        key, found, value = part.strip().partition("=")
        if found and unquote(key) == name:
            texts.append(unquote(SimpleCookie().value_decode(value)[0]))
    return texts


def read_parameter(definition, request, schema, siblings):
    """Whether a server reads the value sent for one declared parameter as valid."""
    name, location, is_required = definition["name"], definition["in"], definition["required"]
    absent = Reading.INVALID if is_required else Reading.VALID
    style = definition.get("style", "simple" if location in ("path", "header") else "form")
    collection_format = definition.get("collectionFormat", style)
    separator = SEPARATORS.get(collection_format, ",")
    if "schema" in definition:
        explode = definition.get("explode", style == "form")
    else:
        explode = collection_format == "multi"
    if location == "query":
        pairs = parse_qsl(urlsplit(request.url).query, keep_blank_values=True)
        texts = [text for key, text in pairs if key == name]
        if schema.allows("object") and (style == "deepObject" or explode):
            reading = read_query_object(definition, pairs, texts, schema, style=style, siblings=siblings)
            if reading is not None:
                return reading
        if not texts and is_required and (schema.is_valid([]) or schema.is_valid({})):
            # A valid empty list or object also sends nothing.
            return Reading.DISPUTED
    elif location == "path":
        text, separator = sent_path_text(request, name, style, explode=explode, separator=separator)
        if text is None:
            return Reading.DISPUTED
        texts = [text]
    elif location == "header":
        value = request.headers.get(name)
        if isinstance(value, bytes):
            value = value.decode("latin-1")
        texts = [] if value is None else [value.strip(" \t")]
    else:
        texts = sent_cookie_texts(request, name)
    if not texts:
        return absent
    best = max(read_scalar(text, schema, is_null_disputed=location == "path") for text in texts)
    if location == "query" and texts == [""] and not is_required:
        # Many servers treat `?name=` as no value.
        best = max(best, Reading.DISPUTED)
    if schema.allows("array"):
        if location in ("query", "cookie"):
            whole = read_array(texts, schema)
            # Reading a joined list as one item ignores its declared style.
            best = max(best, whole if explode or len(texts) > 1 else min(whole, Reading.DISPUTED))
            if texts == [""]:
                best = max(best, read_array([], schema))
        if location != "query" or not explode:
            best = max(best, *(read_joined_array(text, separator, schema) for text in texts))
    elif best is Reading.INVALID and schema.is_valid(texts):
        # A schema that names no type also takes the one-item list some servers build.
        best = Reading.DISPUTED
    if schema.allows("object"):
        best = max(best, *(read_joined_object(text, separator, schema, explode=explode) for text in texts))
    return best


def read_parameters(definitions, request, schemas):
    """The worst reading among the declared parameters."""
    siblings = {definition["name"] for definition in definitions}
    return min(
        read_parameter(definition, request, schema, siblings)
        for definition, schema in zip(definitions, schemas, strict=True)
    )
