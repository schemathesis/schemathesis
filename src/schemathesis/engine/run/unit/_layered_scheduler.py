from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING

from schemathesis.core.errors import InvalidSchema
from schemathesis.core.result import Err, Ok, Result

if TYPE_CHECKING:
    from schemathesis.schemas import APIOperation


class _DispatchedOperation(threading.local):
    """Whether the calling worker holds an operation from the current layer."""

    active = False


class LayeredScheduler:
    """Dispatches layer N + 1 only after every layer N operation finishes, so consumers see what producers created.

    A worker signals completion by asking for its next operation; `release` covers workers that stop asking.
    """

    def __init__(
        self,
        layers: list[list[APIOperation]],
        errors: list[InvalidSchema] | None = None,
    ) -> None:
        assert layers
        self.layers = layers
        self.current_layer_index = 0
        self.current_layer_iterator: Iterator[APIOperation] | None = iter(layers[0])
        self.lock = threading.Condition()
        # Operations dispatched from the current layer that are still running
        self.in_flight = 0
        self._dispatched_operation = _DispatchedOperation()
        self.errors = iter(errors or [])

    def next_operation(self) -> Result[APIOperation, InvalidSchema] | None:
        """Thread-safe; at a layer's end, blocks until its operations finish.

        After the last layer, returns schema errors, then `None`.
        """
        with self.lock:
            # Asking for more work means the previously dispatched operation is done
            self._release()
            while self.current_layer_iterator is not None:
                try:
                    operation = next(self.current_layer_iterator)
                except StopIteration:
                    self._advance_layer()
                    continue
                self.in_flight += 1
                self._dispatched_operation.active = True
                return Ok(operation)
            error = next(self.errors, None)
            return Err(error) if error is not None else None

    def _advance_layer(self) -> None:
        # Called with the lock held, once the current layer has nothing left to dispatch
        layer_index = self.current_layer_index
        if layer_index + 1 >= len(self.layers):
            self.current_layer_iterator = None
            return
        # Wait for the layer to drain, unless another worker already advanced it
        while self.in_flight and layer_index == self.current_layer_index:
            self.lock.wait()
        if layer_index == self.current_layer_index:
            self.current_layer_index += 1
            self.current_layer_iterator = iter(self.layers[self.current_layer_index])

    def release(self) -> None:
        """Mark this worker's operation as finished, for workers that stop asking for more."""
        with self.lock:
            self._release()

    def _release(self) -> None:
        if self._dispatched_operation.active:
            self._dispatched_operation.active = False
            self.in_flight -= 1
            if not self.in_flight:
                self.lock.notify_all()
