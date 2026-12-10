"""Prescriptive fixes.

A report that only says "this thread misses its deadline" leaves the hard part
to the reader.  SchedProof therefore tries the interventions a QNX engineer
actually has, in the order of least disruption to the design, and proves each
one with the same analysis:

1. **Reassign priorities** (Audsley's optimal assignment) - free, no code change.
2. **Defer interrupt work** - turn a handler that runs in interrupt context into
   an ``InterruptAttachEvent()`` pulse serviced by a thread, and pick the
   priority that makes the workload feasible.
3. **Shrink a job** - report exactly how many microseconds a thread's WCET (or a
   critical section) has to lose before every deadline fits.

An intervention carries the modified model, so the caller can re-run the
simulator and the code generator on it and hand the engineer a corrected
artefact rather than an opinion.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from . import rta
from .assign import Assignment, audsley
from .model import CriticalSection, Isr, Model


@dataclass
class Intervention:
    kind: str
    title: str
    passes: bool
    summary: str
    model: Optional[Model] = None
    analysis: Optional[rta.Analysis] = None
    details: List[str] = field(default_factory=list)

    @property
    def actionable(self) -> bool:
        return self.model is not None and self.passes


def _defer_interrupts(model: Model, context_switch_us: int) -> List[Intervention]:
    out: List[Intervention] = []
    handlers = [i for i in model.isrs if i.mode == "handler"]
    if not handlers:
        return out
    for handler in handlers:
        best: Optional[Intervention] = None
        for priority in _candidate_priorities(model):
            trial = model.copy()
            for isr in trial.isrs:
                if isr.name == handler.name:
                    isr.mode = "thread"
                    isr.priority = priority

            analysis, candidate_model = _analyse_best(trial, context_switch_us)
            passes = analysis.verdict == "PASS"
            summary = (
                f"Service {handler.name} in a thread at priority {priority} instead of in "
                f"interrupt context (InterruptAttachEvent + pulse)."
            )
            details = [
                f"{handler.name}: {handler.wcet_us} us every {handler.period_us} us ran above "
                f"every thread and preempted all of them ({handler.utilization*100:.0f}% of the CPU).",
            ]
            if passes:
                details.append(
                    "Resulting plan: "
                    + ", ".join(
                        f"{t.name} {t.priority}" for t in candidate_model.tasks_by_priority()
                    )
                    + f", {handler.name} service thread {priority}."
                )
            candidate = Intervention(
                kind="defer-isr",
                title=f"Defer {handler.name} to an interrupt thread",
                passes=passes,
                summary=summary,
                model=candidate_model,
                analysis=analysis,
                details=details,
            )
            if passes:
                return [candidate]
            if best is None or (candidate.analysis.worst_margin or -1) > (best.analysis.worst_margin or -1):
                best = candidate
        if best is not None:
            out.append(best)
    return out


def _candidate_priorities(model: Model) -> List[int]:
    """Thread priorities worth trying for deferred interrupt work.

    The least disruptive placement is as low as the threads allow, so the
    candidates are walked from the bottom of the application band upwards.
    """
    values = sorted({t.priority for t in model.tasks})
    candidates = []
    for v in values:
        candidates.append(v - 1)
        candidates.append(v + 1)
    candidates = [c for c in candidates if model.priority_min <= c <= model.priority_max]
    candidates.sort()
    seen, unique = set(), []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique[:12]


def _analyse_best(model: Model, context_switch_us: int) -> tuple[rta.Analysis, Model]:
    """Analyse a model after giving priority reassignment its best shot."""
    assignment = audsley(model, context_switch_us=context_switch_us)
    if assignment.feasible:
        fixed = assignment.applied(model)
        fixed_analysis = rta.analyze(fixed, context_switch_us=context_switch_us)
        if fixed_analysis.verdict == "PASS":
            return fixed_analysis, fixed
    analysis = rta.analyze(model, context_switch_us=context_switch_us)
    if analysis.verdict == "PASS":
        return analysis, model
    if assignment.feasible:
        fixed = assignment.applied(model)
        return rta.analyze(fixed, context_switch_us=context_switch_us), fixed
    return analysis, model


def _cs_budget(model: Model, context_switch_us: int) -> List[Intervention]:
    """For blocking-dominated failures: how long may the offending section be?"""
    out: List[Intervention] = []
    analysis = rta.analyze(model, context_switch_us=context_switch_us)
    seen: set = set()
    for failing in analysis.failures:
        if failing.blocking_us <= 0.2 * failing.deadline_us:
            continue
        for source in failing.blocking_sources:
            key = (source.task, source.resource)
            if key in seen:
                continue
            seen.add(key)
            holder = model.task(source.task)
            sections = [cs for cs in holder.critical_sections if cs.resource == source.resource]
            if not sections:
                continue
            original = max(cs.length_us for cs in sections)
            lo, hi, best = 1, original, None
            best_model, best_analysis = None, None
            while lo <= hi:
                mid = (lo + hi) // 2
                trial = model.copy()
                holder_trial = trial.task(holder.name)
                holder_trial.critical_sections = [
                    CriticalSection(
                        resource=cs.resource,
                        length_us=mid if cs.resource == source.resource else cs.length_us,
                        at_us=cs.at_us,
                    )
                    for cs in holder_trial.critical_sections
                ]
                result, used = _analyse_best(trial, context_switch_us)
                if result.verdict == "PASS":
                    best = mid
                    best_model, best_analysis = used, result
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best is None or best >= original:
                continue
            out.append(
                Intervention(
                    kind="critical-section",
                    title=f"Shorten {holder.name}'s {source.resource} section to {best} us",
                    passes=True,
                    summary=(
                        f"{failing.name} loses {failing.blocking_us} us to {holder.name} holding "
                        f"{source.resource}. Holding it for {best} us or less (currently {original} us) "
                        "is the ceiling that lets every deadline fit."
                    ),
                    model=best_model,
                    analysis=best_analysis,
                    details=[
                        "Move logging, flash or UI work out of the guarded region, or split it into "
                        "several shorter sections.",
                        _plan_line(best_model),
                    ],
                )
            )
    return out


def _plan_line(model: Model) -> str:
    return "Plan: " + ", ".join(f"{t.name} {t.priority}" for t in model.tasks_by_priority()) + "."


def _wcet_budget(model: Model, context_switch_us: int) -> List[Intervention]:
    out: List[Intervention] = []
    analysis = rta.analyze(model, context_switch_us=context_switch_us)
    for failing in analysis.failures:
        task = model.task(failing.name)
        if task.wcet_us <= 1:
            continue
        if failing.isr_us > task.deadline_us * 0.5:
            out.append(
                Intervention(
                    kind="info",
                    title=f"Interrupt load, not {task.name}, is the problem",
                    passes=False,
                    summary=(
                        f"{task.name} already loses {failing.isr_us} us of its "
                        f"{task.deadline_us} us deadline to interrupt handlers, so shrinking the "
                        f"job cannot fix it: the interrupt work has to leave interrupt context."
                    ),
                )
            )
            continue
        lo, hi = max(1, task.critical_sum + 1), task.wcet_us
        best = None
        best_model, best_analysis = None, None
        while lo <= hi:
            mid = (lo + hi) // 2
            trial = model.copy()
            trial.task(task.name).wcet_us = mid
            result, used = _analyse_best(trial, context_switch_us)
            if result.verdict == "PASS":
                best = mid
                best_model, best_analysis = used, result
                lo = mid + 1
            else:
                hi = mid - 1
        if best is None or best >= task.wcet_us:
            continue
        cut = task.wcet_us - best
        if cut < task.wcet_us * 0.05:
            continue
        out.append(
            Intervention(
                kind="wcet",
                title=f"Shrink {task.name} by {cut} us",
                passes=True,
                summary=(
                    f"{task.name} must execute in at most {best} us (currently {task.wcet_us} us) "
                    f"for every deadline to fit - a {cut} us ({cut/task.wcet_us*100:.0f}%) cut, "
                    "with the best priority order SchedProof could find."
                ),
                model=best_model,
                analysis=best_analysis,
                details=[
                    "Look for work in the job that can move to a lower-priority thread, be cached, "
                    "or be bounded by a smaller buffer.",
                    _plan_line(best_model) if best_model is not None else "",
                ],
            )
        )
    budget_lines = []
    for t in analysis.tasks:
        budget = rta.blocking_budget(model, model.task(t.name), context_switch_us)
        if budget is None:
            budget_lines.append(f"{t.name}: misses even with zero blocking - blocking is not the problem")
        else:
            budget_lines.append(
                f"{t.name}: can absorb up to {budget} us of blocking (currently {t.blocking_us} us)"
            )
    if budget_lines:
        out.append(
            Intervention(
                kind="info",
                title="Blocking budget",
                passes=True,
                summary="How much mutex blocking each thread can still absorb before it misses.",
                details=budget_lines,
            )
        )
    return out


def propose(model: Model, context_switch_us: int = rta.DEFAULT_CONTEXT_SWITCH_US) -> List[Intervention]:
    """Every intervention worth trying, best first."""
    analysis = rta.analyze(model, context_switch_us=context_switch_us)
    result: List[Intervention] = []

    assignment = audsley(model, context_switch_us=context_switch_us)
    if assignment.feasible:
        fixed = assignment.applied(model)
        fixed_analysis = rta.analyze(fixed, context_switch_us=context_switch_us)
        result.append(
            Intervention(
                kind="priorities",
                title="Reassign priorities (Audsley)",
                passes=fixed_analysis.verdict == "PASS",
                summary="; ".join(
                    f"{name}: {model.task(name).priority} -> {prio}"
                    for name, prio in sorted(assignment.priorities.items())
                ),
                model=fixed,
                analysis=fixed_analysis,
                details=assignment.trace,
            )
        )
    else:
        result.append(
            Intervention(
                kind="priorities",
                title="Reassign priorities (Audsley)",
                passes=False,
                summary="No fixed-priority order fits this workload: the problem is work, not order.",
                details=[assignment.reason],
            )
        )

    if analysis.verdict != "PASS":
        result.extend(_defer_interrupts(model, context_switch_us))
        result.extend(_cs_budget(model, context_switch_us))
        result.extend(_wcet_budget(model, context_switch_us))
    else:
        result.extend(_wcet_budget(model, context_switch_us))
    return result


def recommended(interventions: List[Intervention]) -> Optional[Intervention]:
    for item in interventions:
        if item.passes and item.model is not None:
            return item
    return None
