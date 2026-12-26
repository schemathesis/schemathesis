from __future__ import annotations

from dataclasses import dataclass, field

MIN_SAMPLES = 5
# Optimistic prior for links with fewer than `MIN_SAMPLES` outcomes.
DEFAULT_USE_PROBABILITY = 0.85
# Minimum probability that keeps failing links in exploration.
MIN_PROBABILITY = 0.05


@dataclass(slots=True)
class TransitionScore:
    successes: int = 0
    failures: int = 0
    # Rejections no parser explains; they count against the link only until it has succeeded once.
    unattributed: int = 0

    @property
    def counted_failures(self) -> int:
        if self.successes == 0:
            return self.failures + self.unattributed
        return self.failures

    @property
    def use_probability(self) -> float:
        total = self.successes + self.counted_failures
        if total < MIN_SAMPLES:
            return DEFAULT_USE_PROBABILITY
        return max(MIN_PROBABILITY, self.successes / total)

    def merge(self, other: TransitionScore) -> None:
        self.successes += other.successes
        self.failures += other.failures
        self.unattributed += other.unattributed


@dataclass(slots=True)
class LinkCalibrationState:
    """Double-buffered per-link scores: one Hypothesis run reads a fixed snapshot, so its data tree stays coherent.

    `begin_suite` merges the outcomes recorded during the run into that snapshot.
    """

    frozen_scores: dict[str, TransitionScore] = field(default_factory=dict)
    pending_scores: dict[str, TransitionScore] = field(default_factory=dict)

    def begin_suite(self) -> None:
        for transition_id, score in self.pending_scores.items():
            self.frozen_scores.setdefault(transition_id, TransitionScore()).merge(score)
        self.pending_scores.clear()

    def record(self, transition_id: str, *, success: bool) -> None:
        entry = self.pending_scores.setdefault(transition_id, TransitionScore())
        if success:
            entry.successes += 1
        else:
            entry.failures += 1

    def record_unattributed(self, transition_id: str) -> None:
        self.pending_scores.setdefault(transition_id, TransitionScore()).unattributed += 1

    def use_probability(self, transition_id: str) -> float:
        return self.frozen_scores.get(transition_id, TransitionScore()).use_probability

    def is_calibrated(self, transition_id: str) -> bool:
        score = self.frozen_scores.get(transition_id)
        return score is not None and score.successes + score.counted_failures >= MIN_SAMPLES
