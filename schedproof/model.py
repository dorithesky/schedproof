"""SchedProof workload model.

A *model* is a machine-readable description of a QNX 8.0 real-time workload:
periodic threads with fixed priorities, the mutexes they share, the critical
sections that guard those mutexes, and the interrupt sources that preempt
everything.  It is deliberately small so that it can be written by hand,
generated from a design document, or exported from a QNX build tree.

The model uses microseconds throughout because QNX scheduling decisions and
QNX kernel trace timestamps are both microsecond-scale on the targets this
tool is aimed at.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

POLICIES = ("SCHED_FIFO", "SCHED_RR", "SCHED_SPORADIC", "SCHED_OTHER")
PROTOCOLS = ("inherit", "ceiling", "none")
ISR_MODES = ("handler", "thread")


class ModelError(ValueError):
    """The workload description cannot be analysed."""


# --------------------------------------------------------------------------
# leaf objects
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CriticalSection:
    """A region of a job that runs while holding `resource`."""

    resource: str
    length_us: int
    at_us: int = 0  # execution-time offset inside the job

    def as_dict(self) -> Dict[str, Any]:
        return {"resource": self.resource, "length_us": self.length_us, "at_us": self.at_us}


@dataclass
class Resource:
    """A synchronisation object shared between threads."""

    name: str
    protocol: str = "inherit"  # PTHREAD_PRIO_INHERIT / PTHREAD_PRIO_PROTECT / none
    ceiling: int = 0  # filled in by Model.__post_init__

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "protocol": self.protocol, "ceiling": self.ceiling}


@dataclass
class Task:
    """One periodic thread of the workload."""

    name: str
    priority: int
    period_us: int
    wcet_us: int
    deadline_us: int
    offset_us: int = 0
    policy: str = "SCHED_FIFO"
    critical_sections: List[CriticalSection] = field(default_factory=list)

    @property
    def utilization(self) -> float:
        return self.wcet_us / self.period_us

    @property
    def critical_sum(self) -> int:
        return sum(cs.length_us for cs in self.critical_sections)

    def segments(self) -> List[Tuple]:
        """Execution profile of a single job.

        Returns a list of ``("cpu", us)`` and ``("cs", resource, us)`` tuples in
        execution order, built from the job's critical-section offsets.
        """
        segs: List[Tuple] = []
        consumed = 0
        for cs in sorted(self.critical_sections, key=lambda c: c.at_us):
            gap = cs.at_us - consumed
            if gap > 0:
                segs.append(("cpu", gap))
                consumed += gap
            segs.append(("cs", cs.resource, cs.length_us))
            consumed += cs.length_us
        tail = self.wcet_us - consumed
        if tail > 0:
            segs.append(("cpu", tail))
        return segs

    def shares(self, resource: str) -> bool:
        return any(cs.resource == resource for cs in self.critical_sections)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "period_us": self.period_us,
            "wcet_us": self.wcet_us,
            "deadline_us": self.deadline_us,
            "offset_us": self.offset_us,
            "policy": self.policy,
            "critical_sections": [cs.as_dict() for cs in self.critical_sections],
        }


@dataclass
class Isr:
    """An interrupt source.

    ``mode="handler"`` models a classic QNX interrupt handler: it runs above
    every thread and preempts whatever is running.  ``mode="thread"`` models the
    modern ``InterruptAttachEvent()`` + pulse pattern, where the handler does
    almost nothing and the real work happens in a thread at a chosen priority.
    """

    name: str
    wcet_us: int
    period_us: int
    mode: str = "handler"
    priority: int = 255  # only meaningful for mode="thread"
    offset_us: int = 0

    @property
    def utilization(self) -> float:
        return self.wcet_us / self.period_us

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "wcet_us": self.wcet_us,
            "period_us": self.period_us,
            "mode": self.mode,
            "priority": self.priority,
            "offset_us": self.offset_us,
        }


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------


@dataclass
class Model:
    name: str
    tasks: List[Task]
    resources: Dict[str, Resource] = field(default_factory=dict)
    isrs: List[Isr] = field(default_factory=list)
    description: str = ""
    source: Optional[str] = None
    qnx_version: str = "8.0"
    target: str = "QEMU aarch64le (QNX SDP 8.0)"
    cores: int = 1
    priority_min: int = 1
    priority_max: int = 255

    # -- construction ------------------------------------------------------
    @classmethod
    def from_dict(cls, raw: Dict[str, Any], source: Optional[str] = None) -> "Model":
        if not isinstance(raw, dict):
            raise ModelError("model must be a JSON object")
        tasks_raw = raw.get("tasks")
        if not isinstance(tasks_raw, list) or not tasks_raw:
            raise ModelError("model needs a non-empty 'tasks' list")

        tasks: List[Task] = []
        for item in tasks_raw:
            cs_list = [
                CriticalSection(
                    resource=str(cs["resource"]),
                    length_us=int(cs["length_us"]),
                    at_us=int(cs.get("at_us", 0)),
                )
                for cs in item.get("critical_sections", [])
            ]
            period = int(item["period_us"])
            tasks.append(
                Task(
                    name=str(item["name"]),
                    priority=int(item["priority"]),
                    period_us=period,
                    wcet_us=int(item["wcet_us"]),
                    deadline_us=int(item.get("deadline_us", period)),
                    offset_us=int(item.get("offset_us", 0)),
                    policy=str(item.get("policy", "SCHED_FIFO")).upper(),
                    critical_sections=cs_list,
                )
            )

        resources = {
            str(r["name"]): Resource(
                name=str(r["name"]), protocol=str(r.get("protocol", "inherit")).lower()
            )
            for r in raw.get("resources", [])
        }

        isrs: List[Isr] = []
        for item in raw.get("isrs", []):
            if "rate_hz" in item:
                period = int(round(1_000_000 / float(item["rate_hz"])))
            else:
                period = int(item["period_us"])
            isrs.append(
                Isr(
                    name=str(item["name"]),
                    wcet_us=int(item["wcet_us"]),
                    period_us=period,
                    mode=str(item.get("mode", "handler")).lower(),
                    priority=int(item.get("priority", 255)),
                    offset_us=int(item.get("offset_us", 0)),
                )
            )

        platform = raw.get("platform", {})
        model = cls(
            name=str(raw.get("name", source or "unnamed workload")),
            description=str(raw.get("description", "")),
            tasks=tasks,
            resources=resources,
            isrs=isrs,
            source=source,
            qnx_version=str(platform.get("qnx", "8.0")),
            target=str(platform.get("target", "QEMU aarch64le (QNX SDP 8.0)")),
            cores=int(platform.get("cores", 1)),
            priority_min=int(platform.get("priority_min", 1)),
            priority_max=int(platform.get("priority_max", 255)),
        )
        model.validate()
        return model

    @classmethod
    def load(cls, path: str | Path) -> "Model":
        p = Path(path)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ModelError(f"model file not found: {p}") from exc
        except json.JSONDecodeError as exc:
            raise ModelError(f"{p}: not valid JSON ({exc.msg} at line {exc.lineno})") from exc
        return cls.from_dict(raw, source=str(p))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "platform": {
                "qnx": self.qnx_version,
                "target": self.target,
                "cores": self.cores,
                "priority_min": self.priority_min,
                "priority_max": self.priority_max,
            },
            "tasks": [t.as_dict() for t in self.tasks],
            "resources": [r.as_dict() for r in self.resources.values()],
            "isrs": [i.as_dict() for i in self.isrs],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"

    def copy(self) -> "Model":
        return Model.from_dict(json.loads(json.dumps(self.to_dict())))

    # -- validation --------------------------------------------------------
    def validate(self) -> None:
        seen: set[str] = set()
        for task in self.tasks:
            if task.name in seen:
                raise ModelError(f"duplicate task name: {task.name}")
            seen.add(task.name)
            if task.period_us <= 0:
                raise ModelError(f"{task.name}: period_us must be > 0")
            if task.wcet_us <= 0:
                raise ModelError(f"{task.name}: wcet_us must be > 0")
            if task.wcet_us > task.period_us:
                raise ModelError(
                    f"{task.name}: wcet_us ({task.wcet_us}) exceeds period_us "
                    f"({task.period_us}) - that thread cannot be periodic"
                )
            if task.deadline_us <= 0:
                raise ModelError(f"{task.name}: deadline_us must be > 0")
            if not (self.priority_min <= task.priority <= self.priority_max):
                raise ModelError(
                    f"{task.name}: priority {task.priority} outside the QNX range "
                    f"{self.priority_min}..{self.priority_max}"
                )
            if task.policy not in POLICIES:
                raise ModelError(f"{task.name}: unknown scheduling policy {task.policy}")
            if task.offset_us < 0:
                raise ModelError(f"{task.name}: offset_us must be >= 0")
            if task.critical_sum > task.wcet_us:
                raise ModelError(
                    f"{task.name}: critical sections ({task.critical_sum} us) exceed the "
                    f"job's WCET ({task.wcet_us} us)"
                )
            prev_end = 0
            for cs in sorted(task.critical_sections, key=lambda c: c.at_us):
                if cs.length_us <= 0:
                    raise ModelError(f"{task.name}: critical section on {cs.resource} has zero length")
                if cs.at_us < prev_end:
                    raise ModelError(
                        f"{task.name}: critical sections on {cs.resource} overlap "
                        f"(at_us {cs.at_us} < {prev_end})"
                    )
                prev_end = cs.at_us + cs.length_us
                if cs.resource not in self.resources:
                    # implicit declaration keeps small hand-written models terse
                    self.resources[cs.resource] = Resource(name=cs.resource)
            for name, res in self.resources.items():
                if res.protocol not in PROTOCOLS:
                    raise ModelError(f"resource {name}: unknown protocol {res.protocol}")

        for isr in self.isrs:
            if isr.mode not in ISR_MODES:
                raise ModelError(f"isr {isr.name}: mode must be one of {ISR_MODES}")
            if isr.mode == "thread" and not (self.priority_min <= isr.priority <= self.priority_max):
                raise ModelError(f"isr {isr.name}: priority outside the QNX range")
            if isr.period_us <= 0 or isr.wcet_us <= 0:
                raise ModelError(f"isr {isr.name}: period and cost must be > 0")
        self._compute_ceilings()

    def _compute_ceilings(self) -> None:
        for res in self.resources.values():
            users = [t.priority for t in self.tasks if t.shares(res.name)]
            res.ceiling = max(users) if users else 0

    # -- derived properties ------------------------------------------------
    def total_utilization(self) -> float:
        return sum(t.utilization for t in self.tasks)

    def isr_utilization(self) -> float:
        return sum(i.utilization for i in self.isrs)

    def hyperperiod(self, cap_us: int = 4_000_000) -> int:
        """Least common multiple of the task and ISR periods, capped."""
        h = 1
        for p in [t.period_us for t in self.tasks] + [i.period_us for i in self.isrs]:
            h = _lcm(h, p)
            if h > cap_us:
                return cap_us
        return h

    def tasks_by_priority(self) -> List[Task]:
        return sorted(self.tasks, key=lambda t: -t.priority)

    def task(self, name: str) -> Task:
        for t in self.tasks:
            if t.name == name:
                return t
        raise KeyError(name)

    def warnings(self) -> List[str]:
        out: List[str] = []
        for t in self.tasks:
            if t.policy == "SCHED_RR":
                out.append(
                    f"{t.name} uses SCHED_RR: QNX time-slices equal-priority threads, so its "
                    "worst case includes the timeslice of every thread at its priority."
                )
            if t.deadline_us < t.period_us:
                out.append(
                    f"{t.name} has a constrained deadline ({t.deadline_us} us < period "
                    f"{t.period_us} us) - the response-time test below uses the deadline."
                )
            if t.deadline_us > t.period_us:
                out.append(
                    f"{t.name} has a deadline longer than its period; jobs can queue and the "
                    "analysis treats each job against its own deadline only."
                )
            if t.priority == self.priority_max:
                out.append(
                    f"{t.name} runs at the top QNX priority ({self.priority_max}); reserve that "
                    "level for the system's most urgent thread."
                )
        if self.cores > 1:
            out.append(
                f"model declares {self.cores} cores but SchedProof analyses a single CPU; "
                "bind each analysed thread with ThreadCtl(_NTO_TCTL_RUNMASK) to make that true."
            )
        if self.total_utilization() >= 1.0:
            out.append(
                f"total utilisation is {self.total_utilization():.1%} of one CPU - no priority "
                "assignment can make this workload schedulable; reduce work or add cores."
            )
        return out


def _gcd(a: int, b: int) -> int:
    while b:
        a, b = b, a % b
    return a


def _lcm(a: int, b: int) -> int:
    return a // _gcd(a, b) * b


def load_any(paths: Iterable[str | Path]) -> List[Model]:
    return [Model.load(p) for p in paths]
