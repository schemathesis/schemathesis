"""JSON Schemas for the values of XML Schema components, with one property per particle."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from xmlschema.validators import XsdAnyElement, XsdComplexType, XsdGroup, XsdList, XsdSimpleType, XsdUnion

from schemathesis.specs.soap import formats
from schemathesis.specs.soap.patterns import translate
from schemathesis.specs.soap.wsdl import XSD, UndeclaredMessage, UnsupportedMessage, local_name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from xmlschema.validators import XsdElement, XsdType

    from schemathesis.core.jsonschema.types import JsonSchemaObject
    from schemathesis.specs.soap.wsdl import Operation

ANY_TYPE = f"{XSD}anyType"
DEFINITIONS = "#/$defs/"
# Property name prefix of attributes.
ATTRIBUTE_PREFIX = "@"
# Property with the text of an element that also has attributes.
TEXT_KEY = "$value"
# Elements a nested group is named after, and what joins them.
_NAMED_ELEMENTS = 3
_CHOICE_SEPARATOR = "|"
_SEQUENCE_SEPARATOR = ","
# Values without leading, trailing or repeated whitespace, which the receiver would otherwise remove.
COLLAPSED = r"^(?:\S+(?: \S+)*)?$"
WHITESPACE_FREE = r"^\S+$"
# Pattern syntax that can match whitespace.
_MAY_MATCH_WHITESPACE = (" ", ".", "[^", r"\s", r"\D", r"\W", r"\P", r"\n", r"\r", r"\t")
_BOUND_FACETS = ("minInclusive", "minExclusive", "maxInclusive", "maxExclusive")
_LENGTH_FACETS = ("length", "minLength", "maxLength")
_IGNORED_FACETS = ("whiteSpace", "enumeration")
# Decimal digits a 64-bit float always keeps.
_FLOAT_DIGITS = 15
# Fraction digits of generated decimals, unless the limits of a type need more.
_FRACTION_DIGITS = 6
_FLOAT_LIMIT = 3.4028234e38


def repeats(particle: XsdElement | XsdGroup) -> bool:
    return particle.max_occurs is None or particle.max_occurs > 1


def has_inline_content(group: XsdGroup) -> bool:
    """Whether the particles of a type's content are properties of the type's own object."""
    return group.model in ("sequence", "all") and group.min_occurs == 1 and group.max_occurs == 1


def content_keys(content: XsdGroup) -> list[tuple[str, XsdElement | XsdGroup]]:
    """Property name of each particle of a type's content, which is one nested group unless it occurs once in order."""
    if has_inline_content(content):
        return particle_keys(content)
    # Nothing satisfies an empty choice, and an empty sequence adds nothing.
    return [(_group_name(content), content)] if len(content) or content.model == "choice" else []


def particle_keys(group: XsdGroup) -> list[tuple[str, XsdElement | XsdGroup]]:
    """Property name of each particle of a model group, in document order.

    Elements go by local name and nested groups by the names of their elements, numbered when a name repeats.
    Sequences that occur once inside a sequence add their particles to it. Wildcards have no property.
    """
    keys: list[tuple[str, XsdElement | XsdGroup]] = []
    used: Counter[str] = Counter()
    for particle in _flattened(group):
        if isinstance(particle, XsdAnyElement) or particle.max_occurs == 0:
            continue
        name = _group_name(particle) if isinstance(particle, XsdGroup) else particle.local_name or ""
        used[name] += 1
        keys.append((name if used[name] == 1 else f"{name}#{used[name]}", particle))
    return keys


def _group_name(group: XsdGroup) -> str:
    names = [element.local_name or "" for element in group.iter_elements() if not isinstance(element, XsdAnyElement)]
    if len(names) > _NAMED_ELEMENTS:
        names[_NAMED_ELEMENTS:] = ["..."]
    return (_CHOICE_SEPARATOR if group.model == "choice" else _SEQUENCE_SEPARATOR).join(names) or "any"


def _flattened(group: XsdGroup) -> Iterator[XsdElement | XsdAnyElement | XsdGroup]:
    for particle in group:
        if (
            group.model == "sequence"
            and isinstance(particle, XsdGroup)
            and particle.model == "sequence"
            and particle.min_occurs == 1
            and particle.max_occurs == 1
        ):
            yield from _flattened(particle)
        else:
            yield particle


@dataclass(slots=True)
class RequestSchema:
    # Values the operation accepts as its request body; `None` for an empty SOAP body.
    schema: JsonSchemaObject | None
    # Why optional parts of the message are never generated, by `Type.member`.
    omitted: dict[str, str]


def request_schema(operation: Operation) -> RequestSchema:
    if operation.overloaded:
        raise UnsupportedMessage("overloaded operation")
    message = operation.input
    if message is None:
        raise UnsupportedMessage("operation without an input message")
    if message.use != "literal":
        raise UnsupportedMessage(f'`use="{message.use}"` messages')
    if message.has_headers:
        raise UnsupportedMessage("request with SOAP header parts")
    if message.has_attachments:
        raise UnsupportedMessage("request with attachments")
    for part in message.parts:
        if part.missing is not None:
            raise UndeclaredMessage(part.missing)
    converter = Converter()
    if operation.style == "rpc":
        properties = {}
        for part in message.parts:
            if part.type is None:
                raise UnsupportedMessage(f"rpc message part `{part.name}` declared with `element`")
            properties[part.name] = converter.convert(partial(converter.of_type, part.type))
        schema: JsonSchemaObject = {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
    else:
        if not message.parts:
            return RequestSchema(schema=None, omitted={})
        if len(message.parts) > 1:
            raise UnsupportedMessage("document-style message with several body parts")
        if message.parts[0].element is None:
            raise UnsupportedMessage("document-style message part declared with `type`")
        schema = converter.convert(partial(converter.element, message.parts[0].element))
    referenced = _referenced(schema, converter.definitions)
    omitted = {f"{name}.{member}": reason for name in referenced for member, reason in converter.omitted[name].items()}
    if referenced:
        definitions = {name: value for name, value in converter.definitions.items() if name in referenced}
        schema = {**schema, "$defs": definitions}
    return RequestSchema(schema=schema, omitted=dict(sorted(omitted.items())))


def _referenced(schema: JsonSchemaObject, definitions: dict[str, JsonSchemaObject]) -> set[str]:
    """Names of the definitions `schema` uses, directly or through other definitions."""
    names: set[str] = set()
    stack: list[object] = [schema]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            reference = item.get("$ref")
            if isinstance(reference, str):
                name = unquote(reference.removeprefix(DEFINITIONS))
                if name not in names:
                    names.add(name)
                    stack.append(definitions[name])
            stack.extend(item.values())
    return names


class Converter:
    """Converts the components of one message, keeping its complex types as shared definitions."""

    def __init__(self) -> None:
        self.definitions: dict[str, JsonSchemaObject] = {}
        self._names: dict[int, str] = {}
        # Why optional members of each definition are never generated.
        self.omitted: dict[str, dict[str, str]] = {}
        # The same for the type being converted.
        self._omitted: dict[str, str] = {}
        # Why a type cannot be generated, by its identity.
        self._failed: dict[int, UnsupportedMessage] = {}
        # Types to convert. Nested calls would exceed the recursion limit on long chains of types.
        self._pending: list[XsdComplexType] = []
        self._current: XsdComplexType | None = None
        # Types that refer to a type, by its identity.
        self._dependents: dict[int, dict[int, XsdComplexType]] = {}

    def convert(self, build: Callable[[], JsonSchemaObject]) -> JsonSchemaObject:
        """Result of `build` with every type it refers to converted."""
        build()
        while self._pending:
            self._define(self._pending.pop())
        # Some of the types may have turned out to be unsupported.
        return build()

    def _define(self, type_: XsdComplexType) -> None:
        if id(type_) in self._failed:
            return
        name = self._names[id(type_)]
        self._current = type_
        self._omitted = self.omitted[name] = {}
        try:
            self.definitions[name] = self._complex(type_)
        except UnsupportedMessage as exc:
            self._failed[id(type_)] = exc
            # Types that refer to this one need another form.
            self._pending.extend(self._dependents.get(id(type_), {}).values())
        finally:
            self._current = None
            self._omitted = {}

    def element(self, element: XsdElement) -> JsonSchemaObject:
        if element.abstract:
            raise UnsupportedMessage("abstract element")
        if element.fixed is not None:
            fixed: JsonSchemaObject = {"const": element.fixed}
            if element.type.is_simple():
                return fixed
            return {"allOf": [self.of_type(element.type), {"properties": {TEXT_KEY: fixed}}]}
        schema = self.of_type(element.type)
        # An element without content still needs its required attributes, which `null` has no place for.
        if element.nillable and not any(attribute.use == "required" for attribute in element.attributes.values()):
            return {"anyOf": [schema, {"type": "null"}]}
        return schema

    def of_type(self, type_: XsdType) -> JsonSchemaObject:
        if isinstance(type_, XsdSimpleType):
            return self.simple(type_)
        assert isinstance(type_, XsdComplexType)
        if type_.name == ANY_TYPE:
            # Sent as an empty element.
            return {"type": "object", "additionalProperties": False}
        return self._reference(type_)

    def _reference(self, type_: XsdComplexType) -> JsonSchemaObject:
        if self._current is not None:
            self._dependents.setdefault(id(type_), {})[id(self._current)] = self._current
        if id(type_) in self._failed:
            raise self._failed[id(type_)]
        name = self._names.get(id(type_))
        if name is None:
            # An anonymous type goes by the element that declares it.
            named = type_ if type_.local_name or type_.parent is None else type_.parent
            base = named.local_name or "Anonymous"
            name = base
            suffix = 1
            while name in self.definitions:
                suffix += 1
                name = f"{base}{suffix}"
            self._names[id(type_)] = name
            self.definitions[name] = {}
            self._pending.append(type_)
        return {"$ref": f"{DEFINITIONS}{quote(name)}"}

    def _complex(self, type_: XsdComplexType) -> JsonSchemaObject:
        if type_.abstract:
            raise UnsupportedMessage("abstract type")
        if type_.assertions:
            raise UnsupportedMessage("type with assertions")
        properties: dict[str, JsonSchemaObject] = {}
        required: list[str] = []
        for name, attribute in type_.attributes.items():
            # The wildcard has no name.
            if name is None or attribute.use == "prohibited":
                continue
            key = f"{ATTRIBUTE_PREFIX}{name}"
            try:
                properties[key] = (
                    {"const": attribute.fixed} if attribute.fixed is not None else self.simple(attribute.type)  # type: ignore[arg-type]  # built attributes have a type
                )
            except UnsupportedMessage as exc:
                if attribute.use == "required":
                    raise
                self._omitted[key] = exc.reason
                continue
            if attribute.use == "required":
                required.append(key)
        content = type_.content
        if not isinstance(content, XsdGroup):
            properties[TEXT_KEY] = self.simple(content)
            required.append(TEXT_KEY)
        elif has_inline_content(content):
            self._members(content, properties, required)
        else:
            for key, particle in content_keys(content):
                self._member(key, particle, properties, required)
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

    def _members(self, group: XsdGroup, properties: dict[str, JsonSchemaObject], required: list[str]) -> None:
        for particle in _flattened(group):
            if isinstance(particle, XsdAnyElement) and particle.min_occurs:
                raise UnsupportedMessage("required `xs:any`")
        for key, particle in particle_keys(group):
            self._member(key, particle, properties, required)

    def _member(
        self, key: str, particle: XsdElement | XsdGroup, properties: dict[str, JsonSchemaObject], required: list[str]
    ) -> None:
        try:
            schema = self._group(particle) if isinstance(particle, XsdGroup) else self.element(particle)
        except UnsupportedMessage as exc:
            # A valid message can leave an optional particle out.
            if particle.min_occurs:
                raise
            self._omit(key, particle, exc)
            return
        if repeats(particle):
            schema = {"type": "array", "items": schema, "minItems": particle.min_occurs}
            if particle.max_occurs is not None:
                schema["maxItems"] = particle.max_occurs
        properties[key] = schema
        if particle.min_occurs:
            required.append(key)

    def _omit(self, key: str, particle: XsdElement | XsdGroup, exc: UnsupportedMessage) -> None:
        if isinstance(particle, XsdGroup):
            for element in particle.iter_elements():
                if not isinstance(element, XsdAnyElement):
                    self._omitted[element.local_name or ""] = exc.reason
        else:
            self._omitted[key] = exc.reason

    def _group(self, group: XsdGroup) -> JsonSchemaObject:
        properties: dict[str, JsonSchemaObject] = {}
        required: list[str] = []
        if group.model != "choice":
            self._members(group, properties, required)
            return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
        failure: UnsupportedMessage | None = None
        for key, particle in particle_keys(group):
            try:
                self._member(key, particle, properties, [])
            except UnsupportedMessage as exc:
                failure = exc
                self._omit(key, particle, exc)
        if not properties:
            if failure is not None:
                raise failure
            if any(isinstance(particle, XsdAnyElement) for particle in group):
                raise UnsupportedMessage("required `xs:any`")
            raise UnsupportedMessage("`xs:choice` without elements")
        return {
            "anyOf": [
                {"type": "object", "properties": {key: schema}, "required": [key], "additionalProperties": False}
                for key, schema in properties.items()
            ]
        }

    def simple(self, type_: XsdSimpleType) -> JsonSchemaObject:
        if type_.is_list():
            return self._list(type_)
        if type_.is_union():
            return self._union(type_)
        primitive = getattr(type_, "primitive_type", None)
        builtin = _builtin_name(type_)
        root = local_name(primitive.name) if primitive is not None else builtin
        facets = _facets(type_)
        for name in facets:
            if name not in (
                *_BOUND_FACETS,
                *_LENGTH_FACETS,
                *_IGNORED_FACETS,
                "pattern",
                "totalDigits",
                "fractionDigits",
            ):
                raise UnsupportedMessage(f"`{name}` on `xs:{builtin}`")
        if root in ("IDREF", "ENTITY", "NOTATION") or builtin in ("IDREF", "ENTITY"):
            raise UnsupportedMessage(f"`xs:{builtin}`")
        if "enumeration" in facets:
            if root == "QName":
                raise UnsupportedMessage("enumeration of `xs:QName`")
            return {"enum": _enumeration(type_)}
        if root == "boolean":
            _refuse(facets, ("pattern",), builtin)
            return {"type": "boolean"}
        if root == "decimal":
            _refuse(facets, ("pattern",), builtin)
            return _integer(type_, facets) if _is_integer(type_) else _decimal(facets)
        if root in ("float", "double"):
            _refuse(facets, ("pattern",), builtin)
            schema = _bounded({"type": "number"}, facets, lambda value, _: float(value))
            if root == "float":
                schema["minimum"] = max(schema.get("minimum", -_FLOAT_LIMIT), -_FLOAT_LIMIT)
                schema["maximum"] = min(schema.get("maximum", _FLOAT_LIMIT), _FLOAT_LIMIT)
            return schema
        _refuse(facets, _BOUND_FACETS, builtin)
        if root == "hexBinary":
            _refuse(facets, ("pattern",), builtin)
            low, limit = _length_bounds(type_)
            high = "" if limit is None else limit
            return {"type": "string", "pattern": f"^(?:[0-9A-F]{{2}}){{{low},{high}}}$"}
        if root not in ("string", "anyURI", "QName", "anySimpleType", "anyAtomicType"):
            _refuse(facets, ("pattern", *_LENGTH_FACETS), builtin)
            return {"type": "string", "format": formats.name_for(builtin, root)}
        return self._string(type_, builtin, root)

    def _string(self, type_: XsdSimpleType, builtin: str, root: str) -> JsonSchemaObject:
        schema: JsonSchemaObject = {"type": "string"}
        low, high = _length_bounds(type_)
        if high == 0 and not type_.is_valid(""):
            raise UnsupportedMessage("length limits without a valid value")
        if low:
            schema["minLength"] = low
        if high is not None:
            schema["maxLength"] = high
        steps = _patterns(type_)
        if steps:
            patterns = [translate(alternatives) for alternatives in steps]
            if type_.white_space != "preserve" and any(
                marker in pattern
                for alternatives in steps
                for pattern in alternatives
                for marker in _MAY_MATCH_WHITESPACE
            ):
                patterns.append(COLLAPSED)
            if builtin in formats.LEXICAL_PATTERNS:
                patterns.append(formats.LEXICAL_PATTERNS[builtin])
            if len(patterns) == 1:
                schema["pattern"] = patterns[0]
            else:
                schema["allOf"] = [{"pattern": pattern} for pattern in patterns]
        elif builtin != "string" or root != "string":
            schema["format"] = formats.name_for(builtin, root)
        return schema

    def _list(self, type_: XsdSimpleType) -> JsonSchemaObject:
        if "enumeration" in _facets(type_) or _patterns(type_):
            raise UnsupportedMessage("list type with `enumeration` or `pattern`")
        # A restriction of a list type has the item type of its base.
        items = self.simple(next(ancestor.item_type for ancestor in _chain(type_) if isinstance(ancestor, XsdList)))
        if items.get("type") == "string":
            # Whitespace separates the items.
            if "pattern" in items or "allOf" in items:
                items = {"allOf": [items, {"pattern": WHITESPACE_FREE}]}
            elif items.get("format") in (None, formats.TOKEN):
                items = {**items, "format": formats.NMTOKEN}
        low, high = _length_bounds(type_)
        schema: JsonSchemaObject = {"type": "array", "items": items, "minItems": low}
        if high is not None:
            schema["maxItems"] = high
        return schema

    def _union(self, type_: XsdSimpleType) -> JsonSchemaObject:
        facets = _facets(type_)
        if "enumeration" in facets:
            return {"enum": _enumeration(type_)}
        if _patterns(type_):
            raise UnsupportedMessage("union type with `pattern`")
        members = []
        failure: UnsupportedMessage | None = None
        # A restriction of a union type has the member types of its base.
        for member in next(ancestor.member_types for ancestor in _chain(type_) if isinstance(ancestor, XsdUnion)):
            try:
                members.append(self.simple(member))
            except UnsupportedMessage as exc:
                failure = exc
        if failure is not None and not members:
            raise failure
        return {"anyOf": members}


def _chain(type_: XsdSimpleType) -> Iterator[XsdSimpleType]:
    current: XsdSimpleType | None = type_
    while current is not None:
        yield current
        base = current.base_type
        # A restriction in simple content has a complex type as its base.
        content = base.content if isinstance(base, XsdComplexType) else base
        current = content if isinstance(content, XsdSimpleType) else None


def _length_bounds(type_: XsdSimpleType) -> tuple[int, int | None]:
    """Length limits a type has itself or inherits from the types it restricts."""
    low, high = 0, None
    for ancestor in _chain(type_):
        if ancestor.min_length is not None:
            low = max(low, ancestor.min_length)
        if ancestor.max_length is not None:
            high = ancestor.max_length if high is None else min(high, ancestor.max_length)
    return low, high


def _builtin_name(type_: XsdSimpleType) -> str:
    names = (ancestor.name for ancestor in _chain(type_))
    return next(local_name(name) for name in names if name is not None and name.startswith(XSD))


def _is_integer(type_: XsdSimpleType) -> bool:
    return any(ancestor.name == f"{XSD}integer" for ancestor in _chain(type_))


def _facets(type_: XsdSimpleType) -> dict[str, list[Any]]:
    """Facets of the type and its base types by local name, the most derived first."""
    collected: dict[str, list[Any]] = {}
    for ancestor in _chain(type_):
        is_builtin = ancestor.name is not None and ancestor.name.startswith(XSD)
        for name, facet in ancestor.facets.items():
            # Validators of built-in types have no name, and their patterns are what the format generators follow.
            if name is not None and not (is_builtin and name == f"{XSD}pattern"):
                collected.setdefault(local_name(name), []).append(facet)
    return collected


def _refuse(facets: dict[str, list[Any]], names: tuple[str, ...], builtin: str) -> None:
    for name in names:
        if name in facets:
            raise UnsupportedMessage(f"`{name}` on `xs:{builtin}`")


def _patterns(type_: XsdSimpleType) -> list[list[str]]:
    """Pattern facets by derivation step: a value matches one pattern of every step."""
    return [list(facet.regexps) for facet in _facets(type_).get("pattern", [])]


def _enumeration(type_: XsdSimpleType) -> list[str]:
    """Enumerated values of the most derived type that lists them, as written in the schema, that its limits allow."""
    listing = next(ancestor for ancestor in _chain(type_) if f"{XSD}enumeration" in ancestor.facets).elem
    assert listing is not None
    written = (
        node.get("value", "")
        for path in (f"{XSD}restriction/{XSD}enumeration", f"{XSD}enumeration")
        for node in listing.iterfind(path)
    )
    values = [value for value in written if type_.is_valid(value)]
    if not values:
        raise UnsupportedMessage("enumeration without a valid value")
    return values


def _bounded(
    schema: JsonSchemaObject, facets: dict[str, list[Any]], convert: Callable[[Any, float], float]
) -> JsonSchemaObject:
    for facet, keyword, pick, toward in (
        ("minInclusive", "minimum", max, math.inf),
        ("minExclusive", "exclusiveMinimum", max, math.inf),
        ("maxInclusive", "maximum", min, -math.inf),
        ("maxExclusive", "exclusiveMaximum", min, -math.inf),
    ):
        if facet in facets:
            bound = pick(item.value for item in facets[facet])
            if not math.isinf(bound):
                schema[keyword] = convert(bound, toward)
    return schema


def _float_bound(value: Decimal, toward: float) -> float:
    """The float nearest to a decimal bound that is not outside it."""
    result = float(value)
    if (toward > 0 and Decimal(result) < value) or (toward < 0 and Decimal(result) > value):
        return math.nextafter(result, toward)
    return result


def _integer(type_: XsdSimpleType, facets: dict[str, list[Any]]) -> JsonSchemaObject:
    schema = _bounded({"type": "integer"}, facets, lambda value, _: int(value))
    if "totalDigits" in facets:
        limit = 10 ** min(item.value for item in facets["totalDigits"]) - 1
        schema["minimum"] = max(schema.get("minimum", -limit), -limit)
        schema["maximum"] = min(schema.get("maximum", limit), limit)
    return schema


def _decimal(facets: dict[str, list[Any]]) -> JsonSchemaObject:
    schema = _bounded({"type": "number"}, facets, lambda value, toward: _float_bound(Decimal(value), toward))
    total_digits = min((item.value for item in facets.get("totalDigits", [])), default=None)
    fraction_digits = min((item.value for item in facets.get("fractionDigits", [])), default=total_digits)
    if fraction_digits is None:
        return schema
    # The more digits a value has after the point, the smaller it is, so one number of them does not reach all values.
    branches = {
        digits: branch
        for digits in range(fraction_digits + 1)
        if (branch := _decimal_with(digits, total_digits, facets)) is not None
    }
    if not branches:
        raise UnsupportedMessage("decimal limits without a valid value")
    fewest = min(branches)
    most = max((digits for digits in branches if digits <= _FRACTION_DIGITS), default=fewest)
    return branches[fewest] if fewest == most else {"anyOf": [branches[fewest], branches[most]]}


def _decimal_with(
    fraction_digits: int, total_digits: int | None, facets: dict[str, list[Any]]
) -> JsonSchemaObject | None:
    """Schema of decimals with up to `fraction_digits` digits after the point, unless the limits allow none."""
    if fraction_digits:
        total_digits = _FLOAT_DIGITS if total_digits is None else min(total_digits, _FLOAT_DIGITS)
    # Limits in units of the last digit.
    low, high = -math.inf, math.inf
    if total_digits is not None:
        low, high = 1 - 10**total_digits, 10**total_digits - 1
    for facet, items in facets.items():
        if facet in _BOUND_FACETS:
            for item in items:
                bound = Fraction(item.value) * 10**fraction_digits
                if facet == "minInclusive":
                    low = max(low, math.ceil(bound))
                elif facet == "minExclusive":
                    low = max(low, math.floor(bound) + 1)
                elif facet == "maxInclusive":
                    high = min(high, math.floor(bound))
                else:
                    high = min(high, math.ceil(bound) - 1)
    if low > high:
        return None
    schema: JsonSchemaObject = {"type": "integer"}
    if fraction_digits:
        schema = {"type": "number", "multipleOf": float(Decimal(1).scaleb(-fraction_digits))}
    for keyword, limit in (("minimum", low), ("maximum", high)):
        if not math.isinf(limit):
            schema[keyword] = float(Decimal(limit).scaleb(-fraction_digits)) if fraction_digits else limit
    return schema
