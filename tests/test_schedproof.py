"""Unit tests for SchedProof's analysis, simulation and code generation.

Run with:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from schedproof import advisor, assign, codegen, report, rta, sim  # noqa: E402
from schedproof.model import Model, ModelError  # noqa: E402

EXAMPLES = ROOT / "examples"


def load(name: str) -> Model:
    return Model.load(EXAMPLES / name)


class TestModel(unittest.TestCase):
    def test_rejects_wcet_over_period(self):
        raw = {
            "name": "bad",
            "tasks": [{"name": "t", "priority": 10, "period_us": 100, "wcet_us": 200}],
        }
        with self.assertRaises(ModelError):
            Model.from_dict(raw)

    def test_rejects_priority_outside_qnx_range(self):
        raw = {
            "name": "bad",
            "tasks": [{"name": "t", "priority": 300, "period_us": 100, "wcet_us": 10}],
        }
        with self.assertRaises(ModelError):
            Model.from_dict(raw)

    def test_rejects_overlapping_critical_sections(self):
        raw = {
            "name": "bad",
            "tasks": [
                {
                    "name": "t",
                    "priority": 10,
                    "period_us": 1000,
                    "wcet_us": 100,
                    "critical_sections": [
                        {"resource": "a", "length_us": 40, "at_us": 10},
                        {"resource": "b", "length_us": 40, "at_us": 20},
                    ],
                }
            ],
        }
        with self.assertRaises(ModelError):
            Model.from_dict(raw)

    def test_deadline_defaults_to_period(self):
        raw = {
            "name": "ok",
            "tasks": [{"name": "t", "priority": 10, "period_us": 100, "wcet_us": 10}],
        }
        model = Model.from_dict(raw)
        self.assertEqual(model.tasks[0].deadline_us, 100)

    def test_round_trip(self):
        model = load("medical-pump.json")
        again = Model.from_dict(json.loads(model.to_json()))
        self.assertEqual(model.to_dict(), again.to_dict())

    def test_resource_ceiling_is_max_user(self):
        model = load("medical-pump.json")
        self.assertEqual(model.resources["spi_bus"].ceiling, 60)


class TestResponseTime(unittest.TestCase):
    def test_independent_rm_is_schedulable(self):
        raw = {
            "name": "rm",
            "tasks": [
                {"name": "a", "priority": 30, "period_us": 1000, "wcet_us": 200},
                {"name": "b", "priority": 20, "period_us": 2000, "wcet_us": 300},
                {"name": "c", "priority": 10, "period_us": 4000, "wcet_us": 400},
            ],
        }
        analysis = rta.analyze(Model.from_dict(raw), context_switch_us=0)
        self.assertEqual(analysis.verdict, "PASS")
        self.assertLessEqual(analysis.task("a").response_us, 200)

    def test_blocking_time_is_the_longest_shared_section(self):
        model = load("medical-pump.json")
        b, sources = rta.blocking(model, model.task("dose_loop"))
        self.assertEqual(b, 1850)
        self.assertEqual(sources[0].task, "ui_refresh")
        self.assertEqual(sources[0].resource, "spi_bus")

    def test_pump_dose_loop_misses(self):
        analysis = rta.analyze(load("medical-pump.json"))
        self.assertEqual(analysis.verdict, "FAIL")
        dose = analysis.task("dose_loop")
        self.assertFalse(dose.schedulable)
        self.assertEqual(dose.blocking_us, 1850)
        self.assertGreater(dose.response_us, dose.deadline_us)

    def test_interrupt_load_is_counted(self):
        analysis = rta.analyze(load("adas-fusion.json"))
        torque = analysis.task("torque_loop")
        self.assertFalse(torque.schedulable)
        self.assertGreater(torque.isr_us, 700)

    def test_unbounded_protocol_reports_no_bound(self):
        raw = {
            "name": "none-protocol",
            "tasks": [
                {"name": "hi", "priority": 20, "period_us": 1000, "wcet_us": 100,
                 "critical_sections": [{"resource": "m", "length_us": 10}]},
                {"name": "lo", "priority": 10, "period_us": 5000, "wcet_us": 1000,
                 "critical_sections": [{"resource": "m", "length_us": 900}]},
            ],
            "resources": [{"name": "m", "protocol": "none"}],
        }
        analysis = rta.analyze(Model.from_dict(raw))
        self.assertIsNone(analysis.task("hi").response_us)

    def test_blocking_budget_shrinks_with_interference(self):
        model = load("medical-pump.json")
        budget = rta.blocking_budget(model, model.task("dose_loop"))
        self.assertIsNotNone(budget)
        self.assertLess(budget, 2000)
        self.assertGreater(budget, 1850 - 600)

    def test_zero_context_switch_is_optimistic(self):
        model = load("quadcopter.json")
        with_switch = rta.analyze(model, context_switch_us=2)
        without = rta.analyze(model, context_switch_us=0)
        self.assertLessEqual(without.task("motor_mixer").response_us,
                             with_switch.task("motor_mixer").response_us)


class TestPriorityAssignment(unittest.TestCase):
    def test_audsley_fixes_reversed_priorities(self):
        model = load("quadcopter.json")
        before = rta.analyze(model)
        self.assertEqual(before.verdict, "FAIL")
        assignment = assign.audsley(model)
        self.assertTrue(assignment.feasible)
        fixed = assignment.applied(model)
        after = rta.analyze(fixed)
        self.assertEqual(after.verdict, "PASS")
        self.assertGreater(assignment.priorities["motor_mixer"], model.task("motor_mixer").priority)

    def test_audsley_admits_infeasible_workload(self):
        model = load("robot-arm.json")
        assignment = assign.audsley(model)
        self.assertFalse(assignment.feasible)

    def test_assigned_priorities_stay_in_qnx_range(self):
        model = load("quadcopter.json")
        assignment = assign.audsley(model)
        for value in assignment.priorities.values():
            self.assertGreaterEqual(value, 1)
            self.assertLessEqual(value, 255)


class TestSimulation(unittest.TestCase):
    def test_pump_reproduces_a_deadline_miss(self):
        model = load("medical-pump.json")
        result = sim.simulate(model, horizon_us=model.hyperperiod(), context_switch_us=2)
        self.assertGreaterEqual(len(result.misses), 1)
        self.assertTrue(all(m.task == "dose_loop" for m in result.misses))
        inversion = sim.worst_inversion(result)
        self.assertIsNotNone(inversion)
        self.assertEqual(inversion.resource, "spi_bus")

    def test_tail_jobs_are_not_counted_as_misses(self):
        model = load("quadcopter.json")
        result = sim.simulate(model, horizon_us=model.hyperperiod(), context_switch_us=2)
        for miss in result.misses:
            self.assertLessEqual(miss.release + miss.deadline, result.horizon_us)

    def test_simulated_response_never_exceeds_bound(self):
        model = load("quadcopter.json")
        analysis = rta.analyze(model, context_switch_us=2)
        result = sim.simulate(model, horizon_us=model.hyperperiod(), context_switch_us=2)
        for name, observed in result.max_response().items():
            bound = analysis.task(name).response_us
            self.assertIsNotNone(bound)
            self.assertLessEqual(observed, bound + 2, f"{name}: {observed} > {bound}")

    def test_interrupt_thread_joins_priority_order(self):
        model = load("adas-fusion.json")
        fixed = model.copy()
        fixed.isrs[0].mode = "thread"
        fixed.isrs[0].priority = 30
        result = sim.simulate(fixed, horizon_us=fixed.hyperperiod(), context_switch_us=2)
        self.assertIn("dma_done", {i.entity for i in result.intervals})
        self.assertLess(len(result.misses), 25)


class TestAdvisor(unittest.TestCase):
    def test_adas_fix_defers_the_interrupt(self):
        model = load("adas-fusion.json")
        fixes = advisor.propose(model)
        rec = advisor.recommended(fixes)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.kind, "defer-isr")
        self.assertEqual(rec.analysis.verdict, "PASS")

    def test_pump_fix_shortens_the_critical_section(self):
        model = load("medical-pump.json")
        fixes = advisor.propose(model)
        rec = advisor.recommended(fixes)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.kind, "critical-section")
        self.assertIn("ui_refresh", rec.title)

    def test_robot_arm_needs_less_work(self):
        model = load("robot-arm.json")
        fixes = advisor.propose(model)
        kinds = {f.kind for f in fixes}
        self.assertIn("wcet", kinds)
        rec = advisor.recommended(fixes)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.kind, "wcet")
        self.assertEqual(rec.analysis.verdict, "PASS")
        self.assertLess(rec.model.task("ethercat_tx").wcet_us,
                        model.task("ethercat_tx").wcet_us)


class TestCodeGeneration(unittest.TestCase):
    def setUp(self):
        self.model = load("medical-pump.json")
        self.analysis = rta.analyze(self.model)
        self.code = codegen.generate(
            self.model,
            version="1.0.0",
            responses={t.name: (t.response_us or 0) for t in self.analysis.tasks},
        )

    def test_emits_three_files(self):
        self.assertEqual(
            set(self.code.files),
            {"schedproof_config.h", "schedproof_setup.c", "schedproof_check.c"},
        )

    def test_header_guard_and_plan_values(self):
        header = self.code.files["schedproof_config.h"]
        self.assertIn("#ifndef SCHEDPROOF_CONFIG_H", header)
        self.assertIn("#define SP_TASK_COUNT 3", header)
        self.assertIn("SP_TASK_COUNT 3", header)
        self.assertIn('"dose_loop"', self.code.files["schedproof_setup.c"])

    def test_generated_code_uses_qnx_specific_apis(self):
        setup = self.code.files["schedproof_setup.c"]
        for symbol in ("SchedSet", "pthread_mutexattr_setprotocol",
                       "PTHREAD_PRIO_INHERIT", "InterruptAttachEvent",
                       "SIGEV_PULSE_INIT", "_NTO_INTR_FLAGS_TRK_MSK",
                       "PTHREAD_EXPLICIT_SCHED", "sys/neutrino.h"):
            self.assertIn(symbol, setup)

    def test_generated_c_is_brace_balanced(self):
        for name, body in self.code.files.items():
            self.assertEqual(body.count("{"), body.count("}"), name)
            self.assertEqual(body.count("("), body.count(")"), name)

    def test_priority_ceiling_emits_protect_protocol(self):
        model = self.model.copy()
        model.resources["spi_bus"].protocol = "ceiling"
        code = codegen.generate(model, version="1.0.0")
        self.assertIn("PTHREAD_PRIO_PROTECT", code.files["schedproof_setup.c"])
        self.assertIn("pthread_mutexattr_setprioceiling", code.files["schedproof_setup.c"])

    def test_toolchain_follows_target(self):
        self.assertIn("gcc_ntoaarch64le", self.code.files["schedproof_setup.c"])
        arm = self.model.copy()
        arm.target = "QEMU x86_64 (QNX SDP 8.0)"
        code = codegen.generate(arm, version="1.0.0")
        self.assertIn("gcc_ntox86_64", code.files["schedproof_setup.c"])


class TestReport(unittest.TestCase):
    def test_report_is_self_contained_html(self):
        model = load("medical-pump.json")
        analysis = rta.analyze(model)
        result = sim.simulate(model, context_switch_us=2)
        fixes = advisor.propose(model)
        code = codegen.generate(model, version="1.0.0")
        html = report.render_report(model, analysis, result, interventions=fixes,
                                  generated=code.files)
        self.assertIn("<!doctype html>", html)
        self.assertIn("<svg", html)
        self.assertNotIn('<link', html)
        self.assertNotIn('src="http', html)
        self.assertNotIn('href="http', html)  # no external assets are fetched
        self.assertIn("MISS", html)

    def test_timeline_has_one_row_per_thread(self):
        model = load("quadcopter.json")
        result = sim.simulate(model, context_switch_us=2)
        svg = report.timeline_svg(model, result)
        for task in model.tasks:
            self.assertIn(task.name, svg)


class TestCli(unittest.TestCase):
    def test_analyze_writes_every_artefact(self):
        from schedproof import cli

        with tempfile.TemporaryDirectory() as tmp:
            rc = cli.main([
                "analyze", str(EXAMPLES / "quadcopter.json"),
                "--html", f"{tmp}/r.html",
                "--json", f"{tmp}/r.json",
                "--emit-code", f"{tmp}/qnx",
            ])
            self.assertEqual(rc, 1)  # the example fails as designed
            self.assertTrue(Path(f"{tmp}/r.html").exists())
            payload = json.loads(Path(f"{tmp}/r.json").read_text())
            self.assertEqual(payload["verdict"], "FAIL")
            self.assertTrue(payload["fixes"])
            self.assertTrue(Path(f"{tmp}/qnx/schedproof_setup.c").exists())

    def test_passing_workload_exits_zero(self):
        from schedproof import cli

        raw = {
            "name": "healthy",
            "tasks": [
                {"name": "fast", "priority": 40, "period_us": 1000, "wcet_us": 100},
                {"name": "slow", "priority": 30, "period_us": 5000, "wcet_us": 500},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "healthy.json"
            path.write_text(json.dumps(raw))
            self.assertEqual(cli.main(["analyze", str(path)]), 0)

    def test_bad_model_exits_two(self):
        from schedproof import cli

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json")
            self.assertEqual(cli.main(["analyze", str(path)]), 2)


if __name__ == "__main__":
    unittest.main()
