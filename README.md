# SchedProof

**Prove the timing of a fixed-priority QNX 8.0 workload before it reaches the target.**

QNX exists for one promise: *your code runs, and it runs exactly when it says it
will.* Most teams still find out whether that promise holds by flashing a board,
putting an oscilloscope on a pin, and watching a deadline they did not expect to
miss. SchedProof moves that discovery to before the build: give it your threads,
periods, execution times and mutexes, and it returns a proof, a schedule, the
one number that breaks the design, and the QNX 8.0 C code that fixes it.

```
$ schedproof analyze examples/medical-pump.json --html report.html --emit-code qnx

SchedProof 1.0.0  |  Infusion Pump Controller
  target   QEMU aarch64le (QNX SDP 8.0)
  load     threads  37.5%   interrupts   0.0%
------------------------------------------------------------------------------
  thread                 prio     WCET    period    block      WCRT  deadline  verdict
  adc_sampler              90      150     1,000        0       154     1,000     PASS
  dose_loop                60      250     2,000    1,850     2,562     2,000     MISS
  ui_refresh               20    2,000    20,000        0     2,970    20,000     PASS
------------------------------------------------------------------------------
  verdict  FAIL
    ! dose_loop overruns its 2,000 us deadline by 562 us (blocked 1,850 us, interrupt load 0 us)
        blocked by ui_refresh holding spi_bus for 1,850 us
  sim      31 jobs over 20,000 us, 1 deadline misses, 1 inversions
    ! first miss: dose_loop job 1 released at 2,000 us, finished at 4,368 us (deadline 2,000 us)
------------------------------------------------------------------------------
  fixes    tried in order of least disruption
    [FAIL] Reassign priorities (Audsley)
    [OK  ] Shorten ui_refresh's spi_bus section to 1746 us
    [OK  ] Shrink dose_loop by 104 us
    [OK  ] Blocking budget
------------------------------------------------------------------------------
  apply    Shorten ui_refresh's spi_bus section to 1746 us
  code     qnx/ -> schedproof_config.h, schedproof_setup.c, schedproof_check.c
  html     report.html
```

No dependencies, no build step, no license server: `python3 -m schedproof` runs on
the same laptop that hosts the QNX toolchain, on Windows, macOS or Linux.

---

## What it answers

| Question | How SchedProof answers it |
| --- | --- |
| Does every thread still meet its deadline in the worst case? | Exact fixed-point response-time analysis per thread, including mutex blocking, interrupt load and two dispatcher passes per preemption |
| *Where* does the time go when it does not? | Each thread's worst case is split into job, blocking, interference, interrupt and dispatcher time, with the blocking thread and resource named |
| Would a different priority order fix it? | Audsley's optimal priority assignment, walked level by level with the same test, printed with the reason each level accepted or rejected a thread |
| Would a different *design* fix it? | The prescriptive fixer: defer an interrupt handler to a pulse-serviced thread at the priority that works, cap a critical section at the largest length that fits, or state exactly how many microseconds a job must lose |
| What does the schedule actually look like? | A deterministic discrete-event simulation of the same workload with QNX semantics, rendered as an SVG timeline with deadline markers, misses and priority inversions |
| How do I put the fix in my build? | Generated QNX 8.0 C: `SchedSet()`, `PTHREAD_EXPLICIT_SCHED`, `PTHREAD_PRIO_INHERIT`/`PTHREAD_PRIO_PROTECT`, `InterruptAttachEvent()` pulses, plus an on-target checker that reads the priorities back with `SchedGet()` |

## Quick start

```bash
git clone <repository-url> && cd schedproof
python3 -m schedproof demo            # analyse all four examples, write out/
python3 -m schedproof analyze examples/quadcopter.json --html out/quadcopter.html
python3 -m unittest discover -s tests -v    # 34 tests
```

Every command exits `0` when the workload passes, `1` when a deadline is missed,
and `2` when the model itself is invalid, so it drops into a build script or a
pre-commit hook unchanged.

## Four worked examples

All four live in `examples/`; each one fails for a different reason and is fixed
by a different intervention. Their generated reports are in `docs/reports/`.

| Workload | Verdict | The number that breaks it | The fix SchedProof proves |
| --- | --- | --- | --- |
| `medical-pump.json` — 2 ms insulin dose loop | FAIL | `dose_loop` blocked 1,850 µs by `ui_refresh`'s SPI section, WCRT 2,562 µs > 2,000 µs | Cap the display refresh's SPI section at **1,746 µs** |
| `adas-fusion.json` — 1 ms torque loop | FAIL | A 750 µs DMA handler runs in interrupt context every 2 ms: 38 % of the CPU above every thread, WCRT 1,054 µs > 1,000 µs | Service the DMA completion in a thread at priority **59** (`InterruptAttachEvent` + pulse) |
| `quadcopter.json` — 1 kHz motor mixer | FAIL | The SD logger was given the highest priority; `motor_mixer` WCRT 1,758 µs > 1,000 µs | Reassign priorities with Audsley: `motor_mixer` 235, `state_est` 240, `sd_logger` 230 |
| `robot-arm.json` — six-axis arm controller | OVERLOADED | 104 % of one CPU: no priority order can fix it | Cut `ethercat_tx` from 1,400 µs to **976 µs**, or add a core |

The corrected designs are committed as `examples/fixed/*.json`, together with the
QNX artefacts generated from them (`examples/fixed/*-qnx/`).

## How the analysis works

For each thread `i`, with higher-priority set `hp(i)`, interrupts `I`, and mutex
blocking `B`:

```
R_i = C_i + B_i + Σ_{j∈hp(i)} ⌈R_i / T_j⌉ · C_j + Σ_{k∈I} ⌈R_i / T_k⌉ · C_k + 2 · P_i · s
```

* `R_i` is solved by fixed-point iteration (Joseph–Pandya), starting from
  `C_i + B_i`, and the thread passes when `R_i ≤ D_i`.
* `s` is the QNX dispatcher cost per thread switch (2 µs by default; every
  preemption costs two switches, out and back in). Set it with `--context-switch`.
* `B_i` depends on the synchronisation protocol, which SchedProof reads from the
  model:
  * `PTHREAD_PRIO_INHERIT` — the longest critical section of a *lower*-priority
    thread on a resource `i` also uses;
  * `PTHREAD_PRIO_PROTECT` — the longest section of any lower-priority thread
    whose resource ceiling is at least `i`'s priority (ceilings are computed from
    the model);
  * `none` — reported as **unbounded** rather than given a number it cannot have.
* Threads at the *same* priority are counted as interfering. On QNX a
  `SCHED_FIFO` peer does not preempt, but it does delay the next job's start, and
  the test stays sound by assuming the worse case.
* A blocking budget (`schedproof`'s "Blocking budget" section) is the largest `B`
  that still meets the deadline, found by binary search — monotonicity makes it
  exact.

The simulation in `schedproof/sim.py` replays the same model as an event-driven
scheduler: strict fixed-priority preemption, mutex ownership with transitive
priority inheritance (holders run at the priority of their highest waiter, or at
the resource ceiling when the protocol is protect), interrupt handlers above all
threads, and interrupt threads inside the priority order. It reports per-job
response times, deadline misses and every priority inversion with its duration.

## Evidence of QNX use

The QNX connection is in the artefacts, not in the README's title:

* `schedproof/rta.py` — QNX scheduling semantics: `SCHED_FIFO`/`SCHED_RR`/
  `SCHED_SPORADIC` priorities in the 1–255 range, priority-inheritance and
  priority-ceiling mutex protocols (`PTHREAD_PRIO_INHERIT`,
  `PTHREAD_PRIO_PROTECT`), interrupt handlers that outrank every thread, and the
  QNX dispatcher cost per thread switch.
* `schedproof/codegen.py` emits, for the corrected plan:
  * `schedproof_config.h` — threads, priorities, policies, mutex protocols and
    ceilings, interrupt sources, and the proved worst-case response time of each
    thread;
  * `schedproof_setup.c` — `SchedSet(0, 0, policy, &param)` per thread,
    `pthread_attr_setinheritsched(PTHREAD_EXPLICIT_SCHED)` +
    `pthread_attr_setschedpolicy` + `pthread_attr_setschedparam` when spawning,
    `pthread_mutexattr_setprotocol()` and `pthread_mutexattr_setprioceiling()`,
    `SIGEV_PULSE_INIT(..., SIGEV_PULSE_PRIO_INHERIT, ...)` and
    `InterruptAttachEvent(..., _NTO_INTR_FLAGS_TRK_MSK)` for every interrupt
    source;
  * `schedproof_check.c` — runs on the target, spawns one thread per planned task,
    reads back the real policy and priority with `SchedGet()`, and exits non-zero
    when the running system does not match the plan.
* `examples/fixed/*-qnx/` contains the generated files for each corrected
  workload, and `docs/` serves the HTML reports with their timelines.

Build the generated artefacts with the QNX SDP 8.0 toolchain (`qcc`), on a QNX
host or with the self-hosted QNX Developer Desktop:

```bash
# from a QNX SDP 8.0 host, for an aarch64 QEMU image or Raspberry Pi 5
qcc -Vgcc_ntoaarch64le -Wall -Wextra -O2 -o schedproof_check \
    schedproof_check.c schedproof_setup.c
./schedproof_check
# -> OK: every thread runs at the priority SchedProof proved
```

## Model format

A workload is one JSON file (`schedproof analyze --help` for flags):

```json
{
  "name": "Infusion Pump Controller",
  "description": "what this system does",
  "platform": { "qnx": "8.0", "target": "QEMU aarch64le (QNX SDP 8.0)", "cores": 1 },
  "tasks": [
    {
      "name": "dose_loop",
      "priority": 60,
      "policy": "SCHED_FIFO",
      "period_us": 2000,
      "wcet_us": 250,
      "deadline_us": 2000,
      "offset_us": 0,
      "critical_sections": [
        { "resource": "spi_bus", "length_us": 60, "at_us": 100 }
      ]
    }
  ],
  "resources": [
    { "name": "spi_bus", "protocol": "inherit" }
  ],
  "isrs": [
    { "name": "dma_done", "mode": "handler", "wcet_us": 750, "period_us": 2000 }
  ]
}
```

* `at_us` is the execution-time offset of a critical section inside the job, so
  the simulator and the reporter know when the mutex is taken, not just how long
  it is held.
* `protocol` is `inherit` (`PTHREAD_PRIO_INHERIT`), `ceiling`
  (`PTHREAD_PRIO_PROTECT`) or `none`.
* An ISR is `mode: "handler"` (runs in interrupt context, above every thread) or
  `mode: "thread"` with a `priority` (the `InterruptAttachEvent` + pulse pattern).
* Validation is strict on purpose: WCET over period, priorities outside 1–255,
  overlapping critical sections and unknown policies are refused with a message
  that names the thread, because a quietly "fixed" model proves nothing.

## Assumptions and limits

SchedProof states what it does not model, because a bound is only worth the
assumptions printed next to it:

* **One CPU.** Multi-core models are accepted but the analysis binds each thread
  to one core (QNX `ThreadCtl(_NTO_TCTL_RUNMASK)`); the validator says so.
* **Sporadic servers and timeslicing are approximated.** `SCHED_RR` threads are
  warned about; their slice is treated as part of the worst case, not modelled
  exactly. A `SCHED_SPORADIC` thread should be given its budget as `wcet_us`.
* **One blocking per job** for the priority-inheritance term — the classic
  Sha–Rajkumar–Lehoczky bound. The pessimism of chained blocking is reported
  separately by `rta.chained_blocking_bound()`; the simulator shows the real
  chains.
* **The dispatcher cost is a constant**, default 2 µs per thread switch, not a
  cache-aware model of the target.
* **Generated C is not compiled in CI** (the CI runner has no QNX toolchain);
  the Python analysis, simulation and code generation are tested there, and
  `schedproof_check` is the verification step on a real QNX target.
* **Deadline misses are proven, not observed**: the analysis is exact for the
  model you give it. If your WCET numbers are guesses, the proof inherits the
  guess.

## Repository layout

```
schedproof/
  model.py     workload model, validation, QNX priority/ceiling rules
  rta.py       response-time analysis, blocking, blocking/critical-section budgets
  assign.py    Audsley optimal priority assignment
  sim.py       discrete-event QNX scheduler simulation
  advisor.py   prescriptive fixes (priorities, interrupt deferral, section caps, WCET)
  codegen.py   QNX 8.0 C generation (config, setup, on-target check)
  report.py    self-contained HTML report + SVG timeline
  cli.py       analyze / fix / demo
examples/      four failing workloads and their corrected designs
docs/          the report site (workload reports rendered as static HTML)
tests/         34 unit tests (analysis, simulation, assignment, codegen, CLI)
```

## Roadmap

* Read a real `tracelogger` / System Profiler capture and compare measured
  response times with the proved bound per job.
* Model `SCHED_SPORADIC` servers and QNX adaptive partitioning (`SchedCtl`).
* Multi-core: per-thread runmasks and cross-core interference.
* Import thread tables from an `mkifs` build script or `pidin -F` output.

## License

MIT. See [LICENSE](LICENSE).
