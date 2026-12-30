"""Elements that complex types and SOAP headers contain, as members of JSON objects."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TypeAlias

from xmlschema.validators import XsdAnyElement, XsdAttribute, XsdComplexType, XsdElement, XsdGroup

from schemathesis.core.jsonschema.types import JsonValue
from schemathesis.specs.soap.wsdl import Header

# Property of a message schema with the members of a nested group. Names of XML elements never start with `$`.
GROUP_KEY = "$group"
# Property name prefix of attributes.
ATTRIBUTE_PREFIX = "@"


@dataclass(slots=True)
class Member:
    # Local name of the element, numbered when a name repeats.
    key: str
    element: XsdElement
    min_occurs: int
    max_occurs: int | None

    @property
    def is_list(self) -> bool:
        return self.max_occurs is None or self.max_occurs > 1


@dataclass(slots=True)
class Group:
    model: str
    min_occurs: int
    particles: list[Particle]
    # Whether it repeats elements, so that each of them is a list.
    has_lists: bool
    # Whether different elements can come together in a choice.
    combines_elements: bool


Particle: TypeAlias = Member | XsdAnyElement | Group


def read_headers(headers: list[Header]) -> list[Particle]:
    """Members for the SOAP headers a request can have. Each can be left out: a WSDL does not tell which are needed."""
    used: Counter[str] = Counter()
    return [
        Member(key=_key(header.element, used), element=header.element, min_occurs=0, max_occurs=1)
        for header in headers
        if header.element is not None and header.unsupported is None
    ]


def read_content(content: XsdGroup) -> list[Particle]:
    return _read(content, Counter(), in_choice=False)


def read_attributes(type_: XsdComplexType) -> dict[str, XsdAttribute]:
    """Attributes of a type by key: the local name, numbered when it repeats."""
    chain = [type_]
    while isinstance(chain[-1].base_type, XsdComplexType):
        chain.append(chain[-1].base_type)
    used: Counter[str] = Counter()
    keys: dict[str, str] = {}
    # A type derived from the one that declares an attribute has it under the same key.
    for ancestor in reversed(chain):
        added = [
            item for item in ancestor.attributes.values() if isinstance(item, XsdAttribute) and item.name not in keys
        ]
        # The attribute without a namespace comes first.
        for attribute in sorted(added, key=lambda attribute: attribute.name.startswith("{")):
            keys[attribute.name] = f"{ATTRIBUTE_PREFIX}{_key(attribute, used)}"
    return {keys[item.name]: item for item in type_.attributes.values() if isinstance(item, XsdAttribute)}


def members_of(particles: list[Particle]) -> Iterator[Member]:
    """Elements of the particles and the groups among them, in document order."""
    for particle in particles:
        if isinstance(particle, Member):
            yield particle
        elif isinstance(particle, Group):
            yield from members_of(particle.particles)


def merge_groups(value: JsonValue) -> JsonValue:
    """Generated value with the members of nested groups moved to the objects that contain the groups."""
    if isinstance(value, list):
        return [merge_groups(item) for item in value]
    if not isinstance(value, dict):
        return value
    merged = {}
    for key, item in value.items():
        item = merge_groups(item)
        if key.startswith(GROUP_KEY):
            # A group has no element of its own, so another kind of value in its place has nowhere to go.
            merged.update(item if isinstance(item, dict) else {})
        else:
            merged[key] = item
    return merged


def _key(declaration: XsdElement | XsdAttribute, used: Counter[str]) -> str:
    name = declaration.local_name or ""
    used[name] += 1
    return name if used[name] == 1 else f"{name}#{used[name]}"


def _read(group: XsdGroup, used: Counter[str], *, in_choice: bool) -> list[Particle]:
    if group.max_occurs == 0:
        return []
    is_choice = group.model == "choice"
    # A reference has its own limits and contains only the group it refers to.
    content = group if group.ref is None else group.ref
    # Order means nothing in a repeated choice of elements, so each of them can be a list. Other groups are sent once.
    has_lists = (
        is_choice
        and (group.max_occurs is None or group.max_occurs > 1)
        and all(isinstance(particle, XsdElement) and particle.min_occurs <= 1 for particle in content)
    )
    particles: list[Particle] = []
    for particle in content:
        if isinstance(particle, XsdGroup):
            particles.extend(_read(particle, used, in_choice=is_choice))
        elif particle.max_occurs == 0:
            continue
        elif isinstance(particle, XsdAnyElement):
            particles.append(particle)
        else:
            low, high = (max(group.min_occurs, 1), group.max_occurs) if has_lists else particle.occurs
            particles.append(Member(key=_key(particle, used), element=particle, min_occurs=low, max_occurs=high))
    if not is_choice and not in_choice and (group.min_occurs == 1 or not particles):
        return particles
    return [
        Group(
            model=group.model,
            min_occurs=group.min_occurs,
            particles=particles,
            has_lists=has_lists,
            combines_elements=has_lists and group.max_occurs is None,
        )
    ]
