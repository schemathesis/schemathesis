from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from hypothesis.errors import Unsatisfiable
from jsonschema_rs import ValidationError

from schemathesis import auths
from schemathesis.config import GenerationConfig
from schemathesis.core import INJECTED_PATH_PARAMETER_KEY, NOT_SET
from schemathesis.core.errors import (
    SERIALIZERS_SUGGESTION_MESSAGE,
    InvalidHeadersExample,
    InvalidRegexPattern,
    InvalidSchema,
    SerializationNotPossible,
    UnresolvableReference,
    is_regex_validation_error,
)
from schemathesis.core.parameters import CONTAINER_TO_LOCATION, ParameterLocation
from schemathesis.core.transforms import deepclone
from schemathesis.generation import GenerationMode
from schemathesis.generation._hooks import case_hook_dispatchers
from schemathesis.generation.case import adjust_urlencoded_payload, find_invalid_headers
from schemathesis.generation.coverage import GenerationSession
from schemathesis.generation.hypothesis.examples import add_single_example, generate_one
from schemathesis.generation.hypothesis.reporting import unsatisfiable_cause
from schemathesis.generation.meta import CoveragePhaseData, TestPhase
from schemathesis.hooks import (
    HookContext,
    HookDispatcher,
    call_map_case,
    dispatch_before_add_examples,
)

if TYPE_CHECKING:
    from schemathesis.auths import AuthStorage
    from schemathesis.config import ProjectConfig
    from schemathesis.generation.case import Case
    from schemathesis.generation.feedback import FeedbackSources
    from schemathesis.generation.overrides import Override
    from schemathesis.schemas import APIOperation
    from schemathesis.transport import BaseTransport


@dataclass(slots=True)
class GenerationProblems:
    """Side channel of a case generator: setup errors to report after iteration, media types dropped during it."""

    deferred_errors: list[Exception] = field(default_factory=list)
    unserializable_media_types: set[str] = field(default_factory=set)


class CaseGenerator(Protocol):
    """Progressive source of test cases for a single API operation."""

    @property
    def operation(self) -> APIOperation: ...  # pragma: no cover

    @property
    def problems(self) -> GenerationProblems: ...  # pragma: no cover

    def __iter__(self) -> Iterator[Case]: ...  # pragma: no cover


def _apply_filter_and_map_hooks(
    case: Case, dispatchers: list[HookDispatcher], hook_context: HookContext
) -> Case | None:
    """Run `filter_case` then `map_case` per dispatcher in turn; return `None` when filtered out."""
    for dispatcher in dispatchers:
        for hook in dispatcher.applicable("filter_case", hook_context, case):
            if not hook(hook_context, case):
                return None
        for hook in dispatcher.applicable("map_case", hook_context, case):
            case = call_map_case(hook, hook_context, case)
    return case


def _detach_containers(case: Case) -> None:
    for name in ("path_parameters", "query", "cookies", "body"):
        value = getattr(case, name)
        if isinstance(value, (dict, list)):
            setattr(case, name, deepclone(value))


def without_unserializable_payload(case: Case, transport: BaseTransport, unserializable: set[str]) -> Case | None:
    """`case` stripped of a payload nothing can serialize, or `None` when it cannot be sent without one.

    Every media type that forced the payload out is recorded in `unserializable`.
    """
    if not case.media_type or transport.get_first_matching_media_type(case.media_type) is not None:
        return case
    unserializable.add(case.media_type)
    meta = case.meta
    # A negative case that violates another location keeps its violation without a body, but a positive one
    # asserts that this very payload is accepted.
    if (
        meta is None
        or not isinstance(meta.phase.data, CoveragePhaseData)
        or meta.phase.data.parameter_location == ParameterLocation.BODY
        or meta.generation.mode != GenerationMode.NEGATIVE
    ):
        return None
    case.media_type = None
    case.body = NOT_SET
    return case


def missing_path_parameters_error(operation: APIOperation) -> InvalidSchema | None:
    """The schema error for path parameters the schema uses in its path but never defines."""
    injected = [
        parameter.name
        for parameter in operation.path_parameters
        if parameter.definition.get(INJECTED_PATH_PARAMETER_KEY)
    ]
    if not injected:
        return None
    names = ", ".join(f"'{name}'" for name in injected)
    plural = "s" if len(injected) > 1 else ""
    verb = "are" if len(injected) > 1 else "is"
    return InvalidSchema(f"Path parameter{plural} {names} {verb} not defined")


def _capture_missing_path_parameters(operation: APIOperation, problems: GenerationProblems) -> None:
    # Schema-injected path parameter placeholders surface as a deferred schema error.
    error = missing_path_parameters_error(operation)
    if error is not None:
        problems.deferred_errors.append(error)


class CoverageGenerator:
    """Yield Coverage-phase cases for one operation, applying hooks, auth, and overrides."""

    def __init__(
        self,
        *,
        operation: APIOperation,
        generation_modes: list[GenerationMode],
        generation_config: GenerationConfig,
        auth_storage: AuthStorage | None,
        override: Override,
        feedback: FeedbackSources,
        session: GenerationSession | None = None,
        hooks: HookDispatcher | None = None,
    ) -> None:
        self._operation = operation
        self._generation_modes = generation_modes
        self._generation_config = generation_config
        self._auth_storage = auth_storage
        self._override = override
        self._feedback = feedback
        self._session = session
        self._hooks = hooks
        self._problems = GenerationProblems()
        _capture_missing_path_parameters(operation, self._problems)

    @property
    def operation(self) -> APIOperation:
        return self._operation

    @property
    def problems(self) -> GenerationProblems:
        return self._problems

    def __iter__(self) -> Iterator[Case]:
        operation = self._operation
        auth_context = auths.AuthContext(operation=operation, app=operation.app)
        hook_context = HookContext(operation=operation)
        # Per-test hooks are a pytest-plugin feature; the engine has none.
        dispatchers = case_hook_dispatchers(operation, self._hooks)
        # Cases share values to save memory, so each one needs its own copy when hooks may edit it.
        edited_by_hooks = any(
            dispatcher.defines("map_case") or dispatcher.defines("before_call") for dispatcher in dispatchers
        )

        unserializable = self._problems.unserializable_media_types
        # Matching a media type against every registered serializer is costly and the result never changes here.
        serializable: set[str] = set()
        for case in self._iter_built_cases():
            if case.media_type not in serializable:
                if without_unserializable_payload(case, operation.schema.transport, unserializable) is None:
                    continue
                if case.media_type:
                    serializable.add(case.media_type)
            if edited_by_hooks:
                _detach_containers(case)
            adjust_urlencoded_payload(case)
            auths.set_on_generated_case(case, auth_context, self._auth_storage)
            self._override.apply_to(case)
            case._record_starting_state()
            processed = _apply_filter_and_map_hooks(case, dispatchers, hook_context)
            if processed is None:
                continue
            yield processed

    @property
    def will_rebuild(self) -> bool:
        """Whether what the API just said changes the cases that come next."""
        store = self._feedback.error_feedback
        operation = self._operation
        return store is not None and store.should_rebuild(operation.label, operation.schema.coverage_feedback_kinds)

    def _iter_built_cases(self) -> Iterator[Case]:
        """Cases as the schema builds them; new feedback replaces the ones not taken yet."""
        operation = self._operation
        label, schema = operation.label, operation.schema
        extra_data_source, error_feedback = self._feedback.extra_data_source, self._feedback.error_feedback
        # Values picked again would change every request.
        pool_pick = None if extra_data_source is None else extra_data_source.pick_correlated_values(operation=operation)
        kinds = schema.coverage_feedback_kinds
        store = error_feedback if kinds else None
        taken: set[int] = set()
        is_outdated = True
        while is_outdated:
            is_outdated = False
            if store is not None:
                store.mark_used(label, kinds)
            # One build may repeat a request under another label, so only the ones before it are skipped.
            taken_before = frozenset(taken)
            for case in schema.iter_coverage_cases(
                operation,
                generation_modes=self._generation_modes,
                generation_config=self._generation_config,
                pool_pick=pool_pick,
                error_feedback=error_feedback,
                session=self._session,
            ):
                if store is None:
                    yield case
                    continue
                key = _request_key(case)
                if key in taken_before:
                    continue
                taken.add(key)
                yield case
                if self.will_rebuild:
                    store.count_rebuild(label)
                    is_outdated = True
                    break


def _request_key(case: Case) -> int:
    """Equal for unmodified cases that send the same request."""
    assert case._meta is not None
    known = case._meta._initial_hashes
    content_types = case.multipart_content_types
    return hash(
        (
            case.method,
            case.media_type,
            None if content_types is None else tuple(sorted(content_types.items())),
            *(
                known[location] if location in known else case._hash_container(case.get_container(location))
                for location in CONTAINER_TO_LOCATION.values()
            ),
        )
    )


def build_coverage_generator(
    config: ProjectConfig,
    operation: APIOperation,
    *,
    override: Override,
    feedback: FeedbackSources,
    hooks: HookDispatcher | None = None,
    auth_storage: AuthStorage | None = None,
    session: GenerationSession | None = None,
) -> CoverageGenerator:
    """Coverage-phase generator for `operation`, with the generation settings `config` gives that phase."""
    generation = config.generation_for(operation=operation, phase=TestPhase.COVERAGE.value)
    return CoverageGenerator(
        operation=operation,
        generation_modes=generation.modes,
        generation_config=generation,
        auth_storage=auth_storage,
        override=override,
        feedback=feedback,
        session=session,
        hooks=hooks,
    )


class ExamplesGenerator:
    """Yield Examples-phase cases for one operation, materialized from schema-declared examples."""

    def __init__(
        self,
        *,
        operation: APIOperation,
        override: Override,
        feedback: FeedbackSources,
        fill_missing: bool,
        hooks: HookDispatcher | None = None,
        auth_storage: AuthStorage | None = None,
    ) -> None:
        self._operation = operation
        self._as_strategy_kwargs = {"hooks": hooks, "auth_storage": auth_storage, **override.as_strategy_kwargs()}
        self._hooks = hooks
        self._feedback = feedback
        self._fill_missing = fill_missing
        self._problems = GenerationProblems()
        _capture_missing_path_parameters(operation, self._problems)

    @property
    def operation(self) -> APIOperation:
        return self._operation

    @property
    def problems(self) -> GenerationProblems:
        return self._problems

    def _materialize_strategy_cases(self) -> list[Case]:
        operation = self._operation
        try:
            return [
                generate_one(strategy)
                for strategy in operation.get_strategies_from_examples(
                    fill_missing=self._fill_missing,
                    feedback=self._feedback.for_examples(),
                    **self._as_strategy_kwargs,
                )
            ]
        except (
            InvalidSchema,
            Unsatisfiable,
            UnresolvableReference,
            SerializationNotPossible,
            ValidationError,
        ) as exc:
            self._defer_materialization_error(exc)
            return []

    def _defer_materialization_error(self, exc: Exception) -> None:
        translated = _translate_examples_materialization_error(exc, self._operation)
        # `InvalidSchema` and non-regex `ValidationError` surface in the Coverage phase instead.
        if translated is not None:
            self._problems.deferred_errors.append(translated)

    def __iter__(self) -> Iterator[Case]:
        operation = self._operation
        cases = self._materialize_strategy_cases()

        if self._fill_missing and not cases:
            try:
                add_single_example(
                    operation.as_strategy(
                        phase=TestPhase.EXAMPLES, feedback=self._feedback.for_examples(), **self._as_strategy_kwargs
                    ),
                    cases,
                )
            except (
                InvalidSchema,
                Unsatisfiable,
                UnresolvableReference,
                SerializationNotPossible,
                ValidationError,
            ) as exc:
                self._defer_materialization_error(exc)

        context = HookContext(operation=operation)
        # Per-test hooks are a pytest-plugin feature; the engine has none.
        dispatch_before_add_examples(*case_hook_dispatchers(operation, self._hooks), context=context, examples=cases)

        for case in cases:
            if case.headers is not None:
                invalid_headers = dict(find_invalid_headers(case.headers))
                if invalid_headers:
                    self._problems.deferred_errors.append(InvalidHeadersExample.from_headers(invalid_headers))
                    continue
            adjust_urlencoded_payload(case)
            yield case


def build_examples_generator(
    config: ProjectConfig,
    operation: APIOperation,
    *,
    override: Override,
    feedback: FeedbackSources,
    hooks: HookDispatcher | None = None,
    auth_storage: AuthStorage | None = None,
) -> ExamplesGenerator:
    """Examples-phase generator for `operation`, filling missing examples when `config` enables it."""
    return ExamplesGenerator(
        operation=operation,
        override=override,
        feedback=feedback,
        fill_missing=config.phases_for(operation=operation).examples.fill_missing,
        hooks=hooks,
        auth_storage=auth_storage,
    )


EXAMPLES_GENERATION_FAILURE = "Failed to generate test cases from examples for this API operation"


def _translate_examples_materialization_error(exc: Exception, operation: APIOperation) -> Exception | None:
    """Wrap a materialization-time exception into the user-facing form, or `None` to absorb."""
    if isinstance(exc, Unsatisfiable):
        return Unsatisfiable(f"{EXAMPLES_GENERATION_FAILURE}\n\n{unsatisfiable_cause(operation)}")
    if isinstance(exc, SerializationNotPossible):
        media_types = ", ".join(exc.media_types)
        return SerializationNotPossible(
            f"{EXAMPLES_GENERATION_FAILURE} because of"
            f" unsupported payload media types: {media_types}\n{SERIALIZERS_SUGGESTION_MESSAGE}",
            media_types=exc.media_types,
        )
    if is_regex_validation_error(exc):
        return InvalidRegexPattern.from_jsonschema_rs_error(exc)
    if isinstance(exc, UnresolvableReference):
        return exc
    return None
