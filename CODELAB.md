# Codelab: prove your QNX timing in 20 minutes

**You will** take a real-time workload that misses its deadline, find the exact
number that breaks it, fix the design, and generate the QNX 8.0 code that
implements the fix — without flashing a board, writing a test harness or
touching an oscilloscope.

**You need**: Python 3.10+ and a terminal. Nothing else. (An optional last step
uses a QNX 8.0 target.)

**Time**: about 20 minutes, plus 10 if you do the on-target step.

---

## Step 0 — Get the code (2 min)

```bash
git clone <repository-url> schedproof
cd schedproof
python3 -m unittest discover -s tests
```

Expected:

```
Ran 34 tests in 0.1s
OK
```

If the tests fail, stop here: the analysis is not trustworthy on your machine
and every later number would be meaningless.

---

## Step 1 — Run the four example workloads (3 min)

```bash
python3 -m schedproof demo --out-dir out
```

You get four analyses. Three of them fail, one differently each time:

```
Infusion Pump Controller ............ FAIL   (1.85 ms of mutex blocking)
ADAS Sensor Fusion Node ............. FAIL   (38% of the CPU in interrupt context)
Quadcopter Attitude Loop ............ FAIL   (the logger outranks the motor mixer)
Robot Arm Controller ................ OVERLOADED (104% of one CPU)
```

Open one report:

```bash
# macOS            open out/medical-pump.html
# Linux            xdg-open out/medical-pump.html
# Windows          start out\medical-pump.html
```

**Checkpoint** — the report's first screen shows a red `FAIL` badge, a table with
one row per thread, and the dose loop's `WCRT` (2,562 µs) larger than its
`deadline` (2,000 µs).

---

## Step 2 — Read the report like an engineer (5 min)

Scroll through `out/medical-pump.html`. Four things are worth your attention, in
this order:

1. **Worst-case response time.** The columns are `WCET` (how long the job runs),
   `block` (how long it can be held up by a mutex), `WCRT` (the proved worst case)
   and `deadline`. `dose_loop` needs 2,562 µs of a 2,000 µs deadline: 562 µs over.

2. **Where the time goes.** The bar for `dose_loop` is mostly amber. Amber is
   blocking, and the tooltip names the work: `blocking: 1850 us`. The blue block is
   the job itself (250 µs). The deadline is missed because of a *mutex*, not
   because the dose loop is slow.

3. **The simulated schedule.** Each row is a thread; each bar is a slice of CPU
   time. The magenta bar on the `dose_loop` row is time spent **blocked**, and it
   is longer than the thread's own deadline. The dashed vertical line with the red
   dot is the deadline of the job that missed.

4. **The fix section.** Three interventions were tried, in order of how little
   they disturb the design:

   ```
   [FAIL] Reassign priorities (Audsley)      no order fits: the problem is work, not order
   [OK  ] Shorten ui_refresh's spi_bus section to 1746 us
   [OK  ] Shrink dose_loop by 104 us
   ```

**Checkpoint** — you can answer: *which thread, holding which resource, for how
long, breaks the dose loop?* (`ui_refresh`, `spi_bus`, 1,850 µs.)

That distinction matters: rate-monotonic priorities cannot save a design where a
low-priority thread holds a shared bus for 1,850 µs. Audsley's algorithm proves no
priority order works, so the fix must change the critical section.

---

## Step 3 — Write your own workload (5 min)

Create `my-first.json`:

```json
{
  "name": "My First Workload",
  "platform": { "qnx": "8.0", "target": "QEMU aarch64le (QNX SDP 8.0)" },
  "tasks": [
    { "name": "control", "priority": 200, "period_us": 1000, "wcet_us": 120 },
    { "name": "sample",  "priority": 150, "period_us": 2000, "wcet_us": 200 },
    { "name": "log",     "priority": 100, "period_us": 10000, "wcet_us": 900 }
  ]
}
```

```bash
python3 -m schedproof analyze my-first.json
```

Expected: `verdict PASS`, with `control`'s WCRT around 122 µs against its
1,000 µs deadline.

Now break it. Give `log` a mutex that `control` also needs:

```json
{
  "name": "My First Workload",
  "platform": { "qnx": "8.0", "target": "QEMU aarch64le (QNX SDP 8.0)" },
  "tasks": [
    { "name": "control", "priority": 200, "period_us": 1000, "wcet_us": 120,
      "critical_sections": [{ "resource": "flash", "length_us": 60, "at_us": 40 }] },
    { "name": "sample",  "priority": 150, "period_us": 2000, "wcet_us": 200 },
    { "name": "log",     "priority": 100, "period_us": 10000, "wcet_us": 900,
      "critical_sections": [{ "resource": "flash", "length_us": 700, "at_us": 0 }] }
  ],
  "resources": [{ "name": "flash", "protocol": "inherit" }]
}
```

```bash
python3 -m schedproof analyze my-first.json
```

**Checkpoint** — `control` now shows `block 700`, WCRT ≈ 822 µs and still
`PASS`, while the tool prints `control: can absorb up to 838 us of blocking` in
the blocking budget. Raise the `log` section to `900` and it fails: the same
thread, the same priorities, one number changed.

This is the habit the tool is for: every critical section has a ceiling you can
name before your customer finds it.

---

## Step 4 — Let the tool write the QNX code (3 min)

```bash
python3 -m schedproof analyze examples/quadcopter.json \
    --html out/quadcopter.html --emit-code out/quadcopter-qnx
ls out/quadcopter-qnx
```

```
schedproof_config.h   schedproof_setup.c   schedproof_check.c
```

Read `schedproof_setup.c`. The parts that matter:

```c
pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
pthread_attr_setschedpolicy(&attr, sp_tasks[i].policy);
param.sched_priority = sp_tasks[i].priority;
pthread_attr_setschedparam(&attr, &param);
```

and, for the mutexes:

```c
pthread_mutexattr_setprotocol(&attr, sp_mutexes[i].protocol);   /* PTHREAD_PRIO_INHERIT */
pthread_mutexattr_setprioceiling(&attr, sp_mutexes[i].ceiling); /* PTHREAD_PRIO_PROTECT */
```

The priorities in `sp_tasks[]` are the ones from the **fix**, not from your
original model: `motor_mixer 235`, `state_est 240`, `sd_logger 230`. If you would
rather keep your own numbers, run without the fix section decision:

```bash
python3 -m schedproof fix examples/quadcopter.json --out examples/quadcopter.fixed.json
```

**Checkpoint** — `grep motor_mixer out/quadcopter-qnx/schedproof_config.h` shows
priority `235`, and `grep -c PTHREAD_PRIO_INHERIT out/quadcopter-qnx/schedproof_setup.c`
is at least 1.

---

## Step 5 (optional) — Run the check on a QNX 8.0 target

You need a QNX SDP 8.0 host with `qcc` (free for non-commercial use via QNX
Everywhere) and a QEMU image or Raspberry Pi 5 target.

```bash
# on the QNX host, in the directory holding the generated files
qcc -Vgcc_ntoaarch64le -Wall -Wextra -O2 -o schedproof_check \
    schedproof_check.c schedproof_setup.c
./schedproof_check
```

The checker starts one thread per planned task, reads back what the kernel
actually gave them, and prints:

```
SchedProof 1.0.0 - workload "Quadcopter Attitude Loop"
target: Raspberry Pi 5 aarch64le (QNX SDP 8.0)

thread                 planned    actual planned policy  actual policy   verdict
motor_mixer                235       235 SCHED_FIFO      SCHED_FIFO      ok
state_est                  240       240 SCHED_FIFO      SCHED_FIFO      ok
sd_logger                  230       230 SCHED_FIFO      SCHED_FIFO      ok
...
OK: every thread runs at the priority SchedProof proved
```

A `MISMATCH` line means the running system is not the system that was proved —
which is exactly the failure that otherwise shows up as a mystery latency spike in
the field.

---

## Challenge (10 min)

`examples/robot-arm.json` runs at 104 % of one CPU. Make it pass:

1. with the **smallest** change in work, keeping every thread;
2. with the **smallest** change in threads, keeping every job's work.

```bash
python3 -m schedproof analyze examples/robot-arm.json
```

The `Shrink ethercat_tx by 424 us` card is the answer to (1). For (2), split
`path_plan` — move the collision check into a 10 ms thread at a lower priority —
and re-run. Write both models and compare the verdicts.

---

## What you just did

* Turned a design into numbers: a worst-case bound per thread, with the blocking
  thread and resource named.
* Used an optimal priority assignment to prove that a failing workload *cannot* be
  fixed by priorities, which is a design fact, not an opinion.
* Got a prescriptive, provable fix and the QNX C that implements it.
* Closed the loop on the target with a checker that fails when reality diverges
  from the plan.

## Where to read next

* `README.md` — the model format, the analysis maths, and its assumptions.
* `schedproof/rta.py` — the response-time test and the blocking budgets.
* `schedproof/advisor.py` — how the fixes are searched for.
* `schedproof/codegen.py` — the QNX 8.0 artefacts.
* `examples/` — four workloads, four different failures, four different fixes.
