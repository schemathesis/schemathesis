from __future__ import annotations

import queue
import threading
from contextlib import closing
from typing import TYPE_CHECKING

from schemathesis.core.errors import UnexpectedExit
from schemathesis.engine import Status, events
from schemathesis.engine.run import (
    Phase,
    PhaseName,
    PhaseProgress,
    deferred_interrupt,
    drain_events,
    relay_events,
    report_outage,
)
from schemathesis.generation.feedback import FeedbackSources
from schemathesis.generation.stateful import STATEFUL_TESTS_LABEL

if TYPE_CHECKING:
    from schemathesis.engine.context import EngineContext
    from schemathesis.generation.stateful.state_machine import APIStateMachine

EVENT_QUEUE_TIMEOUT = 0.01


def _stateful_feedback(engine: EngineContext) -> FeedbackSources:
    return FeedbackSources(
        extra_data_source=engine.extra_data_source,
        error_feedback=engine.error_feedback,
        constants_value_source=engine.constants_value_source(),
    )


def _run_state_machines(
    *, state_machine: type[APIStateMachine], event_queue: queue.Queue, engine: EngineContext, crashes: list[Exception]
) -> None:
    from schemathesis.engine.run.stateful._executor import execute_state_machine_loop

    try:
        execute_state_machine_loop(state_machine=state_machine, event_queue=event_queue, engine=engine)
    except Exception as exc:
        crashes.append(exc)
    except SystemExit as exc:
        # Left alone, it silently ends the phase.
        crashes.append(UnexpectedExit(exc))


def execute(engine: EngineContext, phase: Phase) -> events.EventGenerator:
    try:
        state_machine = engine.schema.build_state_machine(
            feedback=_stateful_feedback(engine), link_calibration=engine.link_calibration
        )
    except Exception as exc:
        yield from events.fail_phase(phase, exc, label=STATEFUL_TESTS_LABEL)
        return

    event_queue: queue.Queue = queue.Queue()
    crashes: list[Exception] = []

    thread = threading.Thread(
        target=_run_state_machines,
        kwargs={"state_machine": state_machine, "event_queue": event_queue, "engine": engine, "crashes": crashes},
        name="schemathesis_stateful_tests",
    )
    progress = PhaseProgress()

    try:
        engine.control.raise_dropped_interrupt()
        # Ctrl-C while the worker starts must stop it as well as one during the relay
        with (
            deferred_interrupt(),
            closing(relay_events(event_queue, [thread], timeout=EVENT_QUEUE_TIMEOUT)) as worker_events,
        ):
            thread.start()
            for event in worker_events:
                progress.is_executed = True
                _record_event(engine, event, progress)
                yield event
    except KeyboardInterrupt:
        # Tell the engine thread to stop before `finally` joins it
        engine.stop()
        progress.status = Status.INTERRUPTED
        yield events.Interrupted(phase=PhaseName.STATEFUL_TESTING)
    except BaseException:
        engine.stop()
        raise
    finally:
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join()

    for event in drain_events(event_queue):
        # The phase already reported the interrupt
        if not isinstance(event, events.Interrupted):
            _record_event(engine, event, progress)
            yield event

    # A crash outside a suite leaves no suite status behind, so it must not read as a skipped phase.
    for error in crashes:
        progress.record_error()
        yield events.NonFatalError(
            error=error, phase=phase.name, label=STATEFUL_TESTS_LABEL, related_to_operation=False
        )

    yield from report_outage(engine, phase.name, progress)
    yield events.PhaseFinished(phase=phase, status=progress.final_status(phase), payload=None)


def _record_event(engine: EngineContext, event: events.EngineEvent, progress: PhaseProgress) -> None:
    # ERROR and INTERRUPTED are terminal; later events must not override them
    if (
        isinstance(event, events.SuiteFinished)
        and event.status != Status.SKIP
        and (progress.status is None or progress.status < event.status)
    ):
        progress.status = event.status
    if isinstance(event, events.ScenarioFinished):
        engine.record_observations(event.recorder)
        progress.checks_ran = progress.checks_ran or any(event.recorder.checks.values())
