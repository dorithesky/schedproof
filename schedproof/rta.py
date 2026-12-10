"""Worst-case response-time analysis for fixed-priority QNX workloads.

The maths is the classical exact test for fixed-priority preemptive scheduling
with blocking (Joseph & Pandya response-time analysis, extended with the
priority-inheritance blocking term as in Sha, Rajkumar & Lehoczky):

    R_i = C_i + B_i + I_i + A_i
    I_i = sum over higher-priority j of ceil(R_i / T_j) * C_j
    A_i = overhead of the QNX dispatcher (context switch), once per preemption

``B_i`` is the longest time task *i* can be blocked on a mutex:

* ``PTHREAD_PRIO_INHERIT`` (``protocol="inherit"``): a lower-priority thread
  holding a mutex that *i* also uses can block *i* for one critical section.
* ``PTHREAD_PRIO_PROTECT`` (``protocol="ceiling"``): *i* is blocked by one
  critical section of any lower-priority thread whose resource ceiling is at
  least *i*'s priority (this is stronger than inheritance on QNX because the
  ceiling is raised on lock, not on contention).
* ``protocol="none"``: unbounded - the analysis reports it as such instead of
  pretending there is a bound.

Everything is integer microseconds so that results are comparable with QNX
kernel trace timestamps and are reproducible bit-for-bit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import Model, Task

# QNX dispatcher cost used when a model does not state its own.  2 us covers a
# thread-to-thread context switch on the ARM/x86 targets QNX SDP 8.0 supports,
# including the cache effects of a floating-point save.
DEFAULT_CONTEXT_SWITCH_US = 2


@dataclass
class BlockingSource:
    task: str
    resource: str
    length_us: int
    note: str = ""


@dataclass
class TaskAnalysis:
    name: str
    priority: int
    period_us: int
    wcet_us: int
    deadline_us: int
    response_us: Optional[int]
    blocking_us: int
    interference_us: int
    overhead_us: int
    isr_us: int
    blocking_sources: List[BlockingSource] = field(default_factory=list)
    blocking_provenance: List[BlockingSource] = field(default_factory=list)
    iterations: int = 0

    @property
    def schedulable(self) -> bool:
        return self.response_us is not None and self.response_us <= self.deadline_us

    @property
    def slack_us(self) -> Optional[int]:
        if self.response_us is None:
            return None
        return self.deadline_us - self.response_us

    @property
    def margin(self) -> Optional[float]:
        if self.slack_us is None:
            return None
        return self.slack_us / self.deadline_us

    def as_dict(self) -> Dict:
        return {
            "name": self.name,
            "priority": self.priority,
            "period_us": self.period_us,
            "wcet_us": self.wcet_us,
            "deadline_us": self.deadline_us,
            "response_us": self.response_us,
            "slack_us": self.slack_us,
            "schedulable": self.schedulable,
            "blocking_us": self.blocking_us,
            "interference_us": self.interference_us,
            "isr_us": self.isr_us,
            "overhead_us": self.overhead_us,
            "blocking_sources": [b.__dict__ for b in self.blocking_sources],
        }


@dataclass
class Analysis:
    model_name: str
    utilization: float
    isr_utilization: float
    tasks: List[TaskAnalysis]
    warnings: List[str] = field(default_factory=list)
    context_switch_us: int = DEFAULT_CONTEXT_SWITCH_US

    @property
    def verdict(self) -> str:
        if self.utilization + self.isr_utilization >= 1.0:
            return "OVERLOADED"
        return "PASS" if all(t.schedulable for t in self.tasks) else "FAIL"

    @property
    def failures(self) -> List[TaskAnalysis]:
        return [t for t in self.tasks if not t.schedulable]

    @property
    def worst_margin(self) -> Optional[float]:
        margins = [t.margin for t in self.tasks if t.margin is not None]
        return min(margins) if margins else None

    def task(self, name: str) -> TaskAnalysis:
        for t in self.tasks:
            if t.name == name:
                return t
        raise KeyError(name)

    def as_dict(self) -> Dict:
        return {
            "model": self.model_name,
            "verdict": self.verdict,
            "utilization": round(self.utilization, 6),
            "isr_utilization": round(self.isr_utilization, 6),
            "tasks": [t.as_dict() for t in self.tasks],
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------
# blocking
# --------------------------------------------------------------------------


def blocking(model: Model, task: Task) -> Tuple[int, List[BlockingSource]]:
    """Longest time `task` can be blocked, and where that time comes from."""
    sources: List[BlockingSource] = []
    lower = [t for t in model.tasks if t.priority < task.priority]
    unbounded = False

    for other in lower:
        for cs in other.critical_sections:
            res = model.resources.get(cs.resource)
            if res is None or res.protocol == "none":
                if task.shares(cs.resource):
                    unbounded = True
                continue
            if res.protocol == "inherit":
                if task.shares(cs.resource):
                    sources.append(
                        BlockingSource(
                            task=other.name,
                            resource=cs.resource,
                            length_us=cs.length_us,
                            note="priority inheritance: one critical section",
                        )
                    )
            elif res.protocol == "ceiling":
                if res.ceiling >= task.priority:
                    sources.append(
                        BlockingSource(
                            task=other.name,
                            resource=cs.resource,
                            length_us=cs.length_us,
                            note=f"priority ceiling {res.ceiling} >= {task.priority}",
                        )
                    )

    if unbounded:
        return -1, [
            BlockingSource(
                task="?",
                resource="?",
                length_us=-1,
                note="a shared mutex uses protocol 'none'; blocking is unbounded",
            )
        ] + sources

    if not sources:
        return 0, []
    best = max(sources, key=lambda s: s.length_us)
    return best.length_us, [best]


def chained_blocking_bound(model: Model, task: Task) -> int:
    """Pessimistic PIP bound: every lower-priority thread contributes one section."""
    total = 0
    for other in model.tasks:
        if other.priority >= task.priority:
            continue
        lengths = []
        for cs in other.critical_sections:
            res = model.resources.get(cs.resource)
            if res is None:
                continue
            if res.protocol == "inherit" and task.shares(cs.resource):
                lengths.append(cs.length_us)
            elif res.protocol == "ceiling" and res.ceiling >= task.priority:
                lengths.append(cs.length_us)
        if lengths:
            total += max(lengths)
    return total


# --------------------------------------------------------------------------
# interference
# --------------------------------------------------------------------------


def higher_priority(model: Model, task: Task) -> List[Task]:
    """Threads that can preempt `task` on QNX.

    Equal-priority threads are included: on ``SCHED_FIFO`` a thread never yields
    to its peer by itself, but the peer that is already running delays the
    release-to-start of the next job, which is the same worst case as
    interference.  Being pessimistic here is what keeps the test sound.
    """
    return [t for t in model.tasks if t.priority >= task.priority and t is not task]


def handler_isrs(model: Model) -> List:
    return [i for i in model.isrs if i.mode == "handler"]


# --------------------------------------------------------------------------
# response time
# --------------------------------------------------------------------------


def response_time(
    model: Model,
    task: Task,
    context_switch_us: int = DEFAULT_CONTEXT_SWITCH_US,
    priority_override: Optional[Dict[str, int]] = None,
) -> TaskAnalysis:
    """Exact fixed-point response-time computation for one thread."""
    hp = higher_priority(model, task)
    isrs = handler_isrs(model)
    b_us, sources = blocking(model, task)
    prov = sources
    if b_us < 0:  # unbounded blocking
        return TaskAnalysis(
            name=task.name,
            priority=task.priority,
            period_us=task.period_us,
            wcet_us=task.wcet_us,
            deadline_us=task.deadline_us,
            response_us=None,
            blocking_us=-1,
            interference_us=0,
            overhead_us=0,
            isr_us=0,
            blocking_sources=sources,
        )

    r = task.wcet_us + b_us
    iterations = 0
    limit = max(task.deadline_us, task.period_us) * 4 + model.hyperperiod()
    while True:
        iterations += 1
        interference = 0
        for j in hp:
            interference += -(-r // j.period_us) * j.wcet_us  # ceil
        isr_us = 0
        for i in isrs:
            isr_us += -(-r // i.period_us) * i.wcet_us
        # Every preemption costs two dispatcher passes: out of the preempted
        # thread and back into it.  At minimum the job is dispatched once.
        preemptions = max(1, sum(-(-r // j.period_us) for j in hp) + sum(-(-r // i.period_us) for i in isrs))
        overhead = 2 * preemptions * context_switch_us
        new_r = task.wcet_us + b_us + interference + isr_us + overhead
        if new_r == r:
            break
        r = new_r
        if r > limit:
            return TaskAnalysis(
                name=task.name,
                priority=task.priority,
                period_us=task.period_us,
                wcet_us=task.wcet_us,
                deadline_us=task.deadline_us,
                response_us=None,
                blocking_us=b_us,
                interference_us=interference,
                overhead_us=overhead,
                isr_us=isr_us,
                blocking_sources=sources,
                iterations=iterations,
            )

    return TaskAnalysis(
        name=task.name,
        priority=task.priority,
        period_us=task.period_us,
        wcet_us=task.wcet_us,
        deadline_us=task.deadline_us,
        response_us=r,
        blocking_us=b_us,
        interference_us=r - task.wcet_us - b_us - isr_us - overhead,
        overhead_us=overhead,
        isr_us=isr_us,
        blocking_sources=sources,
        blocking_provenance=prov,
        iterations=iterations,
    )


def analyze(model: Model, context_switch_us: int = DEFAULT_CONTEXT_SWITCH_US) -> Analysis:
    results = [response_time(model, t, context_switch_us) for t in model.tasks_by_priority()]
    warnings = model.warnings()
    if context_switch_us == 0:
        warnings.append("dispatcher overhead is modelled as zero; results are optimistic.")
    return Analysis(
        model_name=model.name,
        utilization=model.total_utilization(),
        isr_utilization=model.isr_utilization(),
        tasks=results,
        warnings=warnings,
        context_switch_us=context_switch_us,
    )


# --------------------------------------------------------------------------
# actionable numbers
# --------------------------------------------------------------------------


def blocking_budget(
    model: Model,
    task: Task,
    context_switch_us: int = DEFAULT_CONTEXT_SWITCH_US,
) -> Optional[int]:
    """How much blocking this thread can still absorb before it misses.

    Returns microseconds of blocking headroom, or ``None`` if the thread misses
    even with zero blocking (the problem is then interference, not a mutex).
    """
    zero = _rta_with_blocking(model, task, 0, context_switch_us)
    if zero is None or zero > task.deadline_us:
        return None
    # Re-run with increasing blocking to find the largest value that still meets
    # the deadline.  B is monotone in R, so a binary search is exact.
    lo, hi = 0, task.deadline_us
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        r = _rta_with_blocking(model, task, mid, context_switch_us)
        if r is not None and r <= task.deadline_us:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _rta_with_blocking(
    model: Model, task: Task, b_us: int, context_switch_us: int
) -> Optional[int]:
    hp = higher_priority(model, task)
    isrs = handler_isrs(model)
    r = task.wcet_us + b_us
    limit = task.deadline_us * 4 + model.hyperperiod()
    for _ in range(10_000):
        interference = sum(-(-r // j.period_us) * j.wcet_us for j in hp)
        isr_us = sum(-(-r // i.period_us) * i.wcet_us for i in isrs)
        preemptions = max(
            1,
            sum(-(-r // j.period_us) for j in hp) + sum(-(-r // i.period_us) for i in isrs),
        )
        new_r = task.wcet_us + b_us + interference + isr_us + 2 * preemptions * context_switch_us
        if new_r == r:
            return r
        r = new_r
        if r > limit:
            return None
    return None


def critical_section_budget(model: Model, task: Task) -> Optional[int]:
    """Largest single critical section of `task` that still leaves it schedulable."""
    if not task.critical_sections:
        return None
    own = response_time(model, task)
    if own.response_us is None or own.response_us > task.deadline_us:
        return 0
    # Critical sections of this task hurt every lower-priority thread that shares
    # the resource; report the largest length that keeps all of them feasible.
    worst = None
    for lower in model.tasks:
        if lower.priority >= task.priority:
            continue
        shares = [cs for cs in task.critical_sections if lower.shares(cs.resource)]
        if not shares:
            continue
        budget = blocking_budget(model, lower)
        if budget is None:
            return 0
        worst = budget if worst is None else min(worst, budget)
    if worst is None:
        return max(cs.length_us for cs in task.critical_sections)
    longest_own = max(cs.length_us for cs in task.critical_sections)
    return min(longest_own, worst)
