"""Compute dependency-based layering of API operations for ordered execution."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Hashable
from contextlib import suppress
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, TypeVar

from schemathesis.core.transport import restful_method_priority

if TYPE_CHECKING:
    from .models import DependencyGraph


Node = TypeVar("Node", bound=Hashable)


def _restful_order_key(label: str) -> tuple[int, str]:
    method = label.split(maxsplit=1)[0]
    return restful_method_priority(method), label


def compute_dependency_layers(graph: DependencyGraph) -> list[list[str]] | None:
    """Group operations into layers that depend only on earlier layers.

    None when no operation depends on another.
    """
    dependencies: dict[str, set[str]] = defaultdict(set)
    producers: dict[int, set[str]] = defaultdict(set)

    for label, node in graph.operations.items():
        for output_slot in node.outputs:
            resource_id = id(output_slot.resource)
            producers[resource_id].add(label)

    for label, node in graph.operations.items():
        for input_slot in node.inputs:
            resource_id = id(input_slot.resource)
            for producer_label in producers[resource_id]:
                if producer_label != label:
                    dependencies[label].add(producer_label)

    if not any(dependencies.values()):
        return None

    layers = _peel_layers({label: [label] for label in graph.operations}, dependencies)
    # Every operation has a dependency, so the graph has cycles
    if not layers:
        return _compute_layers_with_cycles(graph, dependencies)

    processed = {label for layer in layers for label in layer}
    if len(processed) < len(graph.operations):
        # Operations on cycles go to a final layer
        remaining = sorted(set(graph.operations.keys()) - processed, key=_restful_order_key)
        layers.append(remaining)

    return layers


def _peel_layers(operations: dict[Node, list[str]], dependencies: dict[Node, set[Node]]) -> list[list[str]]:
    """Operations of the nodes that depend only on earlier layers; nodes on cycles and behind them are left out."""
    sorter = TopologicalSorter({node: dependencies.get(node, ()) for node in operations})
    # After a cycle is reported, the sorter still yields every node that is not on or behind one
    with suppress(CycleError):
        sorter.prepare()
    layers: list[list[str]] = []
    while sorter.is_active():
        ready = sorter.get_ready()
        layers.append(sorted((label for node in ready for label in operations[node]), key=_restful_order_key))
        sorter.done(*ready)
    return layers


def _compute_layers_with_cycles(graph: DependencyGraph, dependencies: dict[str, set[str]]) -> list[list[str]]:
    """Layer strongly connected components as single units, so cycles do not block layering."""
    sccs = _find_sccs(graph, dependencies)

    scc_by_label: dict[str, int] = {}
    for scc_idx, scc_ops in enumerate(sccs):
        for op_label in scc_ops:
            scc_by_label[op_label] = scc_idx

    scc_dependencies: dict[int, set[int]] = defaultdict(set)
    for op_label, op_deps in dependencies.items():
        scc_idx = scc_by_label[op_label]
        for dep_label in op_deps:
            dep_scc_idx = scc_by_label[dep_label]
            if scc_idx != dep_scc_idx:
                scc_dependencies[scc_idx].add(dep_scc_idx)

    return _peel_layers(dict(enumerate(sccs)), scc_dependencies)


def _find_sccs(graph: DependencyGraph, dependencies: dict[str, set[str]]) -> list[list[str]]:
    """Find strongly connected components using Tarjan's algorithm."""
    index_counter = [0]
    stack: list[str] = []
    lowlinks: dict[str, int] = {}
    index: dict[str, int] = {}
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(op_label: str) -> None:
        index[op_label] = index_counter[0]
        lowlinks[op_label] = index_counter[0]
        index_counter[0] += 1
        stack.append(op_label)
        on_stack.add(op_label)

        for other_label in dependencies.get(op_label, ()):
            if other_label not in index:
                strongconnect(other_label)
                lowlinks[op_label] = min(lowlinks[op_label], lowlinks[other_label])
            elif other_label in on_stack:
                # On the stack, so part of the current SCC
                lowlinks[op_label] = min(lowlinks[op_label], index[other_label])

        # Root of an SCC: pop its members off the stack
        if lowlinks[op_label] == index[op_label]:
            scc: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                scc.append(w)
                if w == op_label:
                    break
            sccs.append(scc)

    for op_label in graph.operations:
        if op_label not in index:
            strongconnect(op_label)

    return sccs
