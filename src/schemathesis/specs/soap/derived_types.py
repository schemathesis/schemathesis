"""Types that an element can have in place of its declared one, which it names with `xsi:type`."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from xmlschema.validators import XsdComplexType

from schemathesis.specs.soap.wsdl import local_name

if TYPE_CHECKING:
    from xmlschema.validators import XsdGlobals, XsdType

# Property with the name of the type, only for types other than the declared one.
TYPE_KEY = "@xsi:type"
# Qualified names of the concrete types an element can have, by the name of its declared type and the name in values.
# The types themselves would keep the whole schema in memory.
_TYPE_NAMES: WeakKeyDictionary[XsdGlobals, dict[str, dict[str, str]]] = WeakKeyDictionary()


def concrete_types(declared: XsdComplexType) -> dict[str, XsdComplexType]:
    """The declared type and the types derived from it that are not abstract, by the name in generated values.

    It is the local name, unless several of them share it.
    """
    maps = declared.maps
    if maps not in _TYPE_NAMES:
        _TYPE_NAMES[maps] = _read_type_names(maps)
    names = _TYPE_NAMES[maps].get(declared.name or "", {})
    return {key: type_ for key, name in names.items() if isinstance(type_ := maps.types[name], XsdComplexType)}


def _read_type_names(maps: XsdGlobals) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, None]] = {}
    for type_ in maps.types.values():
        if not isinstance(type_, XsdComplexType) or type_.abstract:
            continue
        base: XsdType | None = type_
        while isinstance(base, XsdComplexType):
            found.setdefault(base.name or "", {})[type_.name or ""] = None
            base = base.base_type
    result = {}
    for declared, names in found.items():
        used = Counter(map(local_name, names))
        result[declared] = {local_name(name) if used[local_name(name)] == 1 else name: name for name in names}
    return result
