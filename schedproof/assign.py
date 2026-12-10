"""Optimal priority assignment (Audsley's algorithm) for QNX thread priorities.

Rate-monotonic priorities are optimal only when threads are independent.  As
soon as a mutex with priority inheritance joins two threads, the rate-ordered
assignment can be infeasible while another assignment is fine.  Audsley's
optimal priority assignment walks from the lowest priority upwards and picks,
at each level, a thread that meets its deadline given that every still
unassigned thread outranks it.  For a test that is compatible with this
construction (response-time analysis with a priority-independent blocking
term is), the result is optimal: if any assignment passes the test, this one
does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import rta
from .model import Model, Task

# QNX priorities run 1..255.  SchedProof places application threads in a band
# that leaves the top of the range for interrupt-service threads and leaves
# room between threads for future work or a sporadic server to be inserted
# without renumbering everything.
DEFAULT_TOP_PRIORITY = 240
DEFAULT_GAP = 5
DEFAULT_FLOOR = 30


@dataclass
class Assignment:
    feasible: bool
    priorities: Dict[str, int] = field(default_factory=dict)
    order_low_to_high: List[str] = field(default_factory=list)
    trace: List[str] = field(default_factory=list)
    reason: str = ""

    def applied(self, model: Model) -> Model:
        fixed = model.copy()
        for task in fixed.tasks:
            if task.name in self.priorities:
                task.priority = self.priorities[task.name]
        fixed.validate()
        return fixed


def _ranked_model(model: Model, ranks: Dict[str, int]) -> Model:
    ranked = model.copy()
    for task in ranked.tasks:
        if task.name in ranks:
            task.priority = ranks[task.name]
    ranked.validate()
    return ranked


def audsley(
    model: Model,
    context_switch_us: int = rta.DEFAULT_CONTEXT_SWITCH_US,
    top: int = DEFAULT_TOP_PRIORITY,
    gap: int = DEFAULT_GAP,
    floor: int = DEFAULT_FLOOR,
) -> Assignment:
    names = [t.name for t in model.tasks]
    n = len(names)
    ranks: Dict[str, int] = {}          # name -> rank, 1 = lowest
    remaining = list(names)
    trace: List[str] = []

    for level in range(1, n + 1):
        chosen: Optional[str] = None
        for candidate in remaining:
            trial = dict(ranks)
            trial[candidate] = level
            # every still-unassigned thread outranks the candidate at this level
            bump = level
            for other in remaining:
                if other == candidate:
                    continue
                bump += 1
                trial[other] = bump
            ranked = _ranked_model(model, trial)
            result = rta.response_time(ranked, ranked.task(candidate), context_switch_us)
            if result.schedulable:
                chosen = candidate
                trace.append(
                    f"level {level}: {candidate} fits (R={result.response_us} us <= "
                    f"D={result.deadline_us} us, B={result.blocking_us} us)"
                )
                break
            detail = (
                "does not terminate (runaway interference)"
                if result.response_us is None
                else f"R={result.response_us} us > D={result.deadline_us} us"
            )
            trace.append(f"level {level}: {candidate} rejected - {detail}")
        if chosen is None:
            return Assignment(
                feasible=False,
                order_low_to_high=[],
                trace=trace,
                reason=(
                    "no thread can occupy any remaining priority level without missing its "
                    "deadline: the workload is infeasible for fixed-priority scheduling on one "
                    "CPU regardless of priority order"
                ),
            )
        ranks[chosen] = level
        remaining.remove(chosen)

    # rank 1 (lowest) .. n (highest) -> concrete QNX priorities
    priorities: Dict[str, int] = {}
    for name, rank in ranks.items():
        value = top - (n - rank) * gap
        priorities[name] = max(floor, min(255, value))

    order = [name for name, _ in sorted(ranks.items(), key=lambda kv: kv[1])]
    return Assignment(
        feasible=True,
        priorities=priorities,
        order_low_to_high=order,
        trace=trace,
        reason="feasible: this assignment passes the response-time test",
    )


def describe_gap(original: Model, assignment: Assignment) -> List[str]:
    """Human-readable diff between the current and the proposed priorities."""
    lines: List[str] = []
    for task in original.tasks_by_priority():
        new = assignment.priorities.get(task.name)
        if new is None:
            continue
        if new == task.priority:
            lines.append(f"{task.name}: keep {new}")
        else:
            direction = "raise" if new > task.priority else "lower"
            lines.append(f"{task.name}: {direction} {task.priority} -> {new}")
    return lines
