"""SchedProof command line interface."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from . import advisor, codegen, rta, report, sim
from .model import Model, ModelError

VERSION = "1.0.0"
BANNER = f"SchedProof {VERSION}"


def _rule(width: int = 78) -> str:
    return "-" * width


def print_analysis(model: Model, analysis: rta.Analysis, result: Optional[sim.SimulationResult]) -> None:
    print(f"{BANNER}  |  {model.name}")
    print(f"  target   {model.target}")
    print(
        f"  load     threads {analysis.utilization*100:5.1f}%   "
        f"interrupts {analysis.isr_utilization*100:5.1f}%"
    )
    print(_rule())
    print(
        f"  {'thread':22s}{'prio':>5s}{'WCET':>9s}{'period':>10s}{'block':>9s}"
        f"{'WCRT':>10s}{'deadline':>10s}{'verdict':>9s}"
    )
    for t in analysis.tasks:
        verdict = "PASS" if t.schedulable else "MISS"
        print(
            f"  {t.name[:22]:22s}{t.priority:5d}{t.wcet_us:9,d}{t.period_us:10,d}"
            f"{t.blocking_us:9,d}{(t.response_us if t.response_us is not None else 0):10,d}"
            f"{t.deadline_us:10,d}{verdict:>9s}"
        )
    print(_rule())
    print(f"  verdict  {analysis.verdict}")
    for t in analysis.failures:
        if t.response_us is None:
            print(f"    ! {t.name}: no bounded response time (runaway interference or unbounded blocking)")
        else:
            over = t.response_us - t.deadline_us
            print(
                f"    ! {t.name} overruns its {t.deadline_us:,} us deadline by {over:,} us "
                f"(blocked {t.blocking_us:,} us, interrupt load {t.isr_us:,} us)"
            )
            for src in t.blocking_sources:
                if src.length_us > 0:
                    print(f"        blocked by {src.task} holding {src.resource} for {src.length_us:,} us")
    if result is not None:
        print(
            f"  sim      {len(result.jobs)} jobs over {result.horizon_us:,} us, "
            f"{len(result.misses)} deadline misses, {len(result.inversions)} inversions"
        )
        first = sim.first_miss(result)
        if first is not None:
            finish = f"{first.finish:,} us" if first.finish is not None else "never (still queued)"
            print(
                f"    ! first miss: {first.task} job {first.index} released at {first.release:,} us, "
                f"finished at {finish} (deadline {first.deadline:,} us)"
            )


def print_interventions(interventions: List[advisor.Intervention]) -> None:
    print(_rule())
    print("  fixes    tried in order of least disruption")
    for item in interventions:
        mark = "OK  " if item.passes else "FAIL"
        print(f"    [{mark}] {item.title}")
        print(f"           {item.summary}")
        for line in item.details[:4]:
            print(f"           - {line}")
    rec = advisor.recommended(interventions)
    if rec is not None:
        print(_rule())
        print(f"  apply    {rec.title}")
        for task in rec.model.tasks_by_priority():
            print(f"    {task.name:22s} prio {task.priority:3d}")


def cmd_analyze(args: argparse.Namespace) -> int:
    model = Model.load(args.model)
    analysis = rta.analyze(model, context_switch_us=args.context_switch)
    result = None
    if not args.no_sim:
        result = sim.simulate(
            model,
            horizon_us=args.window or None,
            context_switch_us=analysis.context_switch_us,
        )
    print_analysis(model, analysis, result)

    interventions = advisor.propose(model, context_switch_us=args.context_switch)
    if analysis.verdict != "PASS" or args.show_fix:
        print_interventions(interventions)
    rec = advisor.recommended(interventions)

    if rec is not None and rec.analysis is not None and rec.model is not None:
        target_model, target_analysis = rec.model, rec.analysis
    else:
        target_model, target_analysis = model, analysis

    responses = {t.name: (t.response_us or 0) for t in target_analysis.tasks}
    generated = codegen.generate(
        target_model,
        version=VERSION,
        responses=responses,
        model_ref=str(args.model),
    )

    if args.emit_code:
        out = Path(args.emit_code)
        out.mkdir(parents=True, exist_ok=True)
        for name, body in generated.files.items():
            (out / name).write_text(body, encoding="utf-8")
        print(_rule())
        print(f"  code     {out}/ -> {', '.join(generated.files)}")

    if args.json:
        payload = {
            "version": VERSION,
            "model": model.name,
            "verdict": analysis.verdict,
            "analysis": analysis.as_dict(),
            "simulation": {
                "horizon_us": result.horizon_us if result else None,
                "jobs": len(result.jobs) if result else 0,
                "misses": len(result.misses) if result else 0,
                "inversions": len(result.inversions) if result else 0,
                "max_response_us": result.max_response() if result else {},
            },
            "fixes": [
                {
                    "kind": item.kind,
                    "title": item.title,
                    "passes": item.passes,
                    "summary": item.summary,
                    "details": item.details,
                }
                for item in interventions
            ],
            "recommended": rec.title if rec else None,
            "generated": list(generated.files),
        }
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"  json     {args.json}")

    if args.html:
        Path(args.html).parent.mkdir(parents=True, exist_ok=True)
        html_doc = report.render_report(
            model,
            analysis,
            result if result is not None else sim.SimulationResult(horizon_us=0),
            interventions=interventions,
            generated=generated.files,
            window_us=args.window or None,
            version=VERSION,
        )
        Path(args.html).write_text(html_doc, encoding="utf-8")
        print(f"  html     {args.html}")

    return 0 if analysis.verdict == "PASS" else 1


def cmd_fix(args: argparse.Namespace) -> int:
    model = Model.load(args.model)
    analysis = rta.analyze(model, context_switch_us=args.context_switch)
    print_analysis(model, analysis, None)
    interventions = advisor.propose(model, context_switch_us=args.context_switch)
    print_interventions(interventions)
    rec = advisor.recommended(interventions)
    if rec is None or rec.model is None:
        print(_rule())
        print("  no single intervention makes this workload feasible - see the WCET budget above")
        return 1
    out = Path(args.out or Path(args.model).with_suffix(".fixed.json"))
    out.write_text(rec.model.to_json(), encoding="utf-8")
    print(_rule())
    print(f"  wrote    {out}  ({rec.title})")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    base = Path(args.examples)
    models = sorted(m for m in base.glob("*.json") if not m.name.endswith(".fixed.json"))
    if not models:
        print(f"no models found in {base}")
        return 2
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    any_fail = False
    for path in models:
        print()
        print("=" * 78)
        rc = cmd_analyze(
            argparse.Namespace(
                model=str(path),
                html=str(out_dir / (path.stem + ".html")),
                json=str(out_dir / (path.stem + ".json")),
                emit_code=str(out_dir / (path.stem + "-qnx")),
                window=0,
                context_switch=rta.DEFAULT_CONTEXT_SWITCH_US,
                no_sim=False,
                show_fix=True,
            )
        )
        any_fail = any_fail or rc != 0
    print()
    print("=" * 78)
    print(f"{BANNER}: {len(models)} workloads analysed, reports in {out_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="schedproof",
        description=(
            "SchedProof - prove (or break) the timing of a fixed-priority QNX 8.0 workload "
            "before it reaches the target."
        ),
    )
    parser.add_argument("--version", action="version", version=BANNER)
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("model", help="path to a workload model (.json)")
    common.add_argument(
        "--context-switch",
        type=int,
        default=rta.DEFAULT_CONTEXT_SWITCH_US,
        dest="context_switch",
        help=f"QNX dispatcher cost per preemption in us (default {rta.DEFAULT_CONTEXT_SWITCH_US})",
    )

    p = sub.add_parser("analyze", parents=[common], help="analyse a workload and write reports")
    p.add_argument("--html", help="write a self-contained HTML report here")
    p.add_argument("--json", help="write the analysis as JSON here")
    p.add_argument("--emit-code", dest="emit_code", help="write QNX C artefacts into this directory")
    p.add_argument("--window", type=int, default=0, help="simulate/render only this many us")
    p.add_argument("--no-sim", action="store_true", help="skip the schedule simulation")
    p.add_argument("--fix", dest="show_fix", action="store_true", help="always print the fixes")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("fix", parents=[common], help="write a corrected model")
    p.add_argument("--out", help="where to write the corrected model")
    p.set_defaults(func=cmd_fix)

    p = sub.add_parser("demo", help="analyse every example and write all reports")
    p.add_argument("--examples", default="examples")
    p.add_argument("--out-dir", default="out", dest="out_dir")
    p.set_defaults(func=cmd_demo, model=None, context_switch=rta.DEFAULT_CONTEXT_SWITCH_US)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ModelError as exc:
        print(f"model error: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
