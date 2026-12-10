"""Discrete-event simulation of the same workload QNX would run.

Response-time analysis gives a bound; this simulator gives the *schedule*.
It runs the workload on a modelled single CPU with QNX semantics:

* strict fixed-priority preemption (``SCHED_FIFO``): a thread runs until it
  blocks, finishes, or a strictly higher-priority thread becomes ready;
* mutex ownership with either priority inheritance (a holder runs at the
  priority of the highest waiter, transitively) or priority ceiling (a holder
  runs at the resource ceiling);
* interrupt handlers that preempt every thread, and interrupt threads that
  join the normal priority order.

The output is an interval timeline, per-job response times, deadline misses and
every priority inversion the run produced - the artefacts SchedProof renders in
its report and uses to tell a designer *which* thread to change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import Model, Task

MAX_EVENTS = 2_000_000


@dataclass
class Interval:
    entity: str
    start: int
    end: int
    kind: str  # "cpu" | "cs" | "isr" | "overhead" | "blocked"

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass
class JobRecord:
    task: str
    index: int
    release: int
    finish: Optional[int] = None
    deadline: int = 0
    blocked_us: int = 0

    @property
    def response(self) -> Optional[int]:
        return None if self.finish is None else self.finish - self.release

    @property
    def missed(self) -> bool:
        r = self.response
        return r is None or r > self.deadline


@dataclass
class Inversion:
    blocked_task: str
    holder: str
    resource: str
    start: int
    duration: int


@dataclass
class SimulationResult:
    horizon_us: int
    intervals: List[Interval] = field(default_factory=list)
    jobs: List[JobRecord] = field(default_factory=list)
    inversions: List[Inversion] = field(default_factory=list)
    deadlock: bool = False
    unfinished: List[str] = field(default_factory=list)

    @property
    def misses(self) -> List[JobRecord]:
        """Jobs whose deadline fell inside the simulated window and were not met.

        Jobs released near the horizon cannot finish inside it; they are listed in
        ``unfinished`` instead of being reported as misses.
        """
        return [
            j
            for j in self.jobs
            if j.missed and (j.release + j.deadline) <= self.horizon_us
        ]

    def max_response(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for job in self.jobs:
            r = job.response
            if r is None:
                continue
            if job.task not in out or r > out[job.task]:
                out[job.task] = r
        return out

    def busy_us(self, entity: str) -> int:
        return sum(i.length for i in self.intervals if i.entity == entity and i.kind in ("cpu", "cs"))


@dataclass
class _Job:
    task: Task
    index: int
    release: int
    segs: List[Tuple]
    remaining: int
    blocked_since: Optional[int] = None
    blocked_total: int = 0
    held: Optional[str] = None
    record: Optional[JobRecord] = None

    @property
    def prio(self) -> int:
        return self.task.priority


class Simulator:
    def __init__(
        self,
        model: Model,
        horizon_us: Optional[int] = None,
        context_switch_us: int = 0,
    ) -> None:
        self.model = model
        self.context_switch_us = context_switch_us
        self.horizon = horizon_us if horizon_us is not None else model.hyperperiod()
        self.tasks: List[Task] = list(model.tasks)
        # interrupt threads behave exactly like periodic threads with no mutexes
        for isr in model.isrs:
            if isr.mode == "thread":
                self.tasks.append(
                    Task(
                        name=isr.name,
                        priority=isr.priority,
                        period_us=isr.period_us,
                        wcet_us=isr.wcet_us,
                        deadline_us=isr.period_us,
                        offset_us=isr.offset_us,
                    )
                )
        self.handlers = [i for i in model.isrs if i.mode == "handler"]
        self.result = SimulationResult(horizon_us=self.horizon)

    # -- helpers -----------------------------------------------------------
    def _effective_priority(self, job: _Job, seen: Optional[set] = None) -> int:
        seen = seen or set()
        if id(job) in seen:
            return job.prio
        seen.add(id(job))
        prio = job.prio
        for res, holder in self.owner.items():
            if holder is not job:
                continue
            if self.model.resources[res].protocol == "none":
                continue
            for waiter in self.waiters.get(res, []):
                prio = max(prio, self._effective_priority(waiter, seen))
            if self.model.resources[res].protocol == "ceiling":
                prio = max(prio, self.model.resources[res].ceiling)
        return prio

    def _record_block(self, job: _Job, resource: str, now: int) -> None:
        holder = self.owner[resource]
        job.blocked_since = now
        self.waiters.setdefault(resource, []).append(job)
        if holder.prio < job.prio:
            self.result.inversions.append(
                Inversion(
                    blocked_task=job.task.name,
                    holder=holder.task.name,
                    resource=resource,
                    start=now,
                    duration=0,  # filled when unblocked
                )
            )

    def _unblock(self, resource: str, now: int) -> None:
        waiters = self.waiters.get(resource, [])
        if not waiters:
            return
        best = max(waiters, key=lambda j: (self._effective_priority(j), -j.release))
        waiters.remove(best)
        if best.blocked_since is not None:
            waited = now - best.blocked_since
            best.blocked_total += waited
            if best.record is not None:
                best.record.blocked_us += waited
            self.result.intervals.append(
                Interval(best.task.name, best.blocked_since, now, "blocked")
            )
            best.blocked_since = None
        for inv in self.result.inversions:
            if inv.blocked_task == best.task.name and inv.duration == 0:
                inv.duration = waited
                break
        self.owner[resource] = best
        best.held = resource

    # -- main loop ---------------------------------------------------------
    def run(self) -> SimulationResult:
        model = self.model
        now = 0
        next_release: Dict[str, int] = {t.name: t.offset_us for t in self.tasks}
        next_isr: Dict[str, int] = {i.name: i.offset_us for i in self.handlers}
        ready: List[_Job] = []
        self.owner: Dict[str, _Job] = {}
        self.waiters: Dict[str, List[_Job]] = {}
        counters: Dict[str, int] = {t.name: 0 for t in self.tasks}
        last_runner: Optional[_Job] = None
        events = 0

        def spawn(task: Task, release: int) -> _Job:
            record = JobRecord(
                task=task.name,
                index=counters[task.name],
                release=release,
                deadline=task.deadline_us,
            )
            counters[task.name] += 1
            segs = task.segments()
            job = _Job(
                task=task,
                index=record.index,
                release=release,
                segs=list(segs),
                remaining=segs[0][-1] if segs else 0,
                record=record,
            )
            self.result.jobs.append(record)
            return job

        while now < self.horizon:
            events += 1
            if events > MAX_EVENTS:
                self.result.unfinished.append("simulation aborted: too many events")
                break

            # 1. releases due now
            for task in self.tasks:
                while next_release[task.name] <= now and next_release[task.name] < self.horizon:
                    ready.append(spawn(task, next_release[task.name]))
                    next_release[task.name] += task.period_us

            # 2. interrupt handlers preempt everything
            due = [name for name, t in next_isr.items() if t <= now]
            if due:
                name = min(due, key=lambda n: next_isr[n])
                isr = next(i for i in self.handlers if i.name == name)
                start = now
                now = start + isr.wcet_us
                self.result.intervals.append(Interval(name, start, now, "isr"))
                next_isr[name] += isr.period_us
                continue

            # 3. choose the highest effective-priority runnable job
            blocked_ids = {id(j) for ws in self.waiters.values() for j in ws}
            candidates = [j for j in ready if id(j) not in blocked_ids]
            if not candidates:
                future = list(next_release.values()) + list(next_isr.values())
                nxt = min([t for t in future if t > now], default=self.horizon)
                if nxt >= self.horizon:
                    break
                now = nxt
                continue
            job = max(
                candidates,
                key=lambda j: (self._effective_priority(j), -j.release, j.task.name),
            )

            # 4. dispatcher overhead when the CPU changes thread
            if self.context_switch_us and last_runner is not None and last_runner is not job:
                start = now
                now += self.context_switch_us
                self.result.intervals.append(
                    Interval(job.task.name, start, now, "overhead")
                )
            last_runner = job

            seg = job.segs[0]
            if seg[0] == "cs":
                resource = seg[1]
                holder = self.owner.get(resource)
                if holder is not None and holder is not job:
                    self._record_block(job, resource, now)
                    continue
                if holder is None:
                    self.owner[resource] = job
                    job.held = resource

            # 5. run until the segment ends, a higher-priority release, or an IRQ
            run_end = now + job.remaining
            eff = self._effective_priority(job)
            preemptions = [
                t for name, t in next_release.items() if now < t < run_end
                and self._prio_of(name) > eff
            ]
            irqs = [t for t in next_isr.values() if now < t < run_end]
            stop = min([run_end] + preemptions + irqs)
            kind = "cs" if seg[0] == "cs" else "cpu"
            self.result.intervals.append(Interval(job.task.name, now, stop, kind))
            job.remaining -= stop - now
            now = stop

            if job.remaining > 0:
                continue  # preempted

            # 6. segment finished
            if kind == "cs":
                resource = seg[1]
                if self.owner.get(resource) is job:
                    del self.owner[resource]
                job.held = None
                self._unblock(resource, now)

            job.segs.pop(0)
            if job.segs:
                job.remaining = job.segs[0][-1]
                continue

            # 7. job finished
            job.record.finish = now
            if job.record.missed:
                pass  # collected through result.misses
            if job in ready:
                ready.remove(job)

        # jobs still queued at the horizon
        for job in ready:
            if job.record.finish is None:
                self.result.unfinished.append(f"{job.task.name}#{job.index}")
        if not ready and self.waiters and now >= self.horizon:
            self.result.deadlock = True
        return self.result

    def _prio_of(self, name: str) -> int:
        for t in self.tasks:
            if t.name == name:
                return t.priority
        return 0


def simulate(
    model: Model,
    horizon_us: Optional[int] = None,
    context_switch_us: int = 0,
) -> SimulationResult:
    return Simulator(model, horizon_us=horizon_us, context_switch_us=context_switch_us).run()


def first_miss(result: SimulationResult) -> Optional[JobRecord]:
    misses = sorted(result.misses, key=lambda j: (j.release, j.task))
    return misses[0] if misses else None


def worst_inversion(result: SimulationResult) -> Optional[Inversion]:
    inversions = [i for i in result.inversions if i.duration > 0]
    if not inversions:
        return None
    return max(inversions, key=lambda i: i.duration)
