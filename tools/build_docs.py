#!/usr/bin/env python3
"""Build the static artefacts committed to the repository.

    python3 tools/build_docs.py

Writes, from the four example workloads:

  docs/reports/<name>.html     the HTML report judges and readers can open
  examples/fixed/<name>.json   the corrected design (when a fix exists)
  examples/fixed/<name>-qnx/   the QNX 8.0 C generated from that design
  docs/index.html              the report index

The generator is checked in so the committed artefacts can be reproduced with one
command after a change to the analyser.
"""

from __future__ import annotations

import html
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from schedproof import advisor, codegen, rta, report, sim  # noqa: E402
from schedproof.cli import VERSION  # noqa: E402
from schedproof.model import Model  # noqa: E402


def build() -> int:
    docs = ROOT / "docs"
    reports = docs / "reports"
    fixed_dir = ROOT / "examples" / "fixed"
    reports.mkdir(parents=True, exist_ok=True)
    fixed_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    for path in sorted(ROOT.joinpath("examples").glob("*.json")):
        if path.name.endswith(".fixed.json"):
            continue
        model = Model.load(path)
        analysis = rta.analyze(model)
        result = sim.simulate(model, context_switch_us=analysis.context_switch_us)
        fixes = advisor.propose(model)
        rec = advisor.recommended(fixes)

        target_model = rec.model if rec and rec.model is not None else model
        target_analysis = rec.analysis if rec and rec.analysis is not None else analysis
        responses = {t.name: (t.response_us or 0) for t in target_analysis.tasks}
        generated = codegen.generate(
            target_model, version=VERSION, responses=responses, model_ref=str(path.name)
        )

        html_doc = report.render_report(
            model,
            analysis,
            result,
            interventions=fixes,
            generated=generated.files,
            version=VERSION,
        )
        out_report = reports / f"{path.stem}.html"
        out_report.write_text(html_doc, encoding="utf-8")

        if rec is not None and rec.model is not None:
            fixed_model = rec.model
            (fixed_dir / f"{path.stem}.json").write_text(fixed_model.to_json(), encoding="utf-8")
            code_out = fixed_dir / f"{path.stem}-qnx"
            if code_out.exists():
                shutil.rmtree(code_out)
            code_out.mkdir(parents=True)
            for name, body in generated.files.items():
                (code_out / name).write_text(body, encoding="utf-8")

        failing = ", ".join(
            f"{t.name} ({t.response_us:,} us of {t.deadline_us:,} us)" if t.response_us
            else t.name
            for t in analysis.failures
        ) or "none"
        rows.append(
            {
                "name": model.name,
                "stem": path.stem,
                "verdict": analysis.verdict,
                "util": f"{analysis.utilization*100:.1f}%",
                "failing": failing,
                "fix": rec.title if rec is not None else "reduce work or add a core",
                "model": str(path.relative_to(ROOT)),
            }
        )

    (docs / "index.html").write_text(_index(rows), encoding="utf-8")
    print(f"wrote {len(rows)} reports to {reports.relative_to(ROOT)}")
    return 0


def _index(rows) -> str:
    cards = []
    for row in rows:
        state = {"PASS": "ok", "FAIL": "bad", "OVERLOADED": "warn"}[row["verdict"]]
        cards.append(
            f"""<a class="card" href="reports/{row['stem']}.html">
  <div class="head"><strong>{html.escape(row['name'])}</strong><span class="tag {state}">{row['verdict']}</span></div>
  <div class="meta mono">{html.escape(row['model'])} &middot; load {row['util']}</div>
  <div class="meta">failing: {html.escape(row['failing'])}</div>
  <div class="meta fix">fix: {html.escape(row['fix'])}</div>
</a>"""
        )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SchedProof - QNX 8.0 timing reports</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin:0; background:#070c16; color:#e2e8f0;
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
.wrap {{ max-width: 880px; margin:0 auto; padding:56px 24px 80px; }}
h1 {{ font-size: 30px; margin:0 0 8px; letter-spacing:-0.02em; }}
p.lead {{ color:#94a3b8; margin:0 0 28px; line-height:1.6; }}
.mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
.grid {{ display:grid; gap:14px; grid-template-columns: 1fr 1fr; }}
@media (max-width: 720px) {{ .grid {{ grid-template-columns: 1fr; }} }}
.card {{ display:block; text-decoration:none; color:inherit; background:#0d1526;
  border:1px solid #1b2740; border-radius:14px; padding:18px 20px; transition:border-color .15s; }}
.card:hover {{ border-color:#2f4a7a; }}
.head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:8px; }}
.tag {{ font-size:11px; padding:3px 9px; border-radius:999px; text-transform:uppercase; letter-spacing:.05em; }}
.tag.ok {{ background:#052e1b; color:#4ade80; border:1px solid #14532d; }}
.tag.bad {{ background:#2c0a0a; color:#f87171; border:1px solid #7f1d1d; }}
.tag.warn {{ background:#2b1d05; color:#fbbf24; border:1px solid #78350f; }}
.meta {{ color:#94a3b8; font-size:12.5px; margin-top:4px; }}
.meta.fix {{ color:#7dd3fc; }}
footer {{ margin-top:36px; color:#64748b; font-size:12.5px; }}
a {{ color:#7dd3fc; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>SchedProof</h1>
  <p class="lead">Four fixed-priority QNX 8.0 workloads, analysed. Each report proves a
  worst-case response time per thread, names the exact resource that breaks a deadline,
  simulates the schedule, and generates the QNX C that implements the fix.</p>
  <div class="grid">
    {''.join(cards)}
  </div>
  <footer>
    Generated by <span class="mono">tools/build_docs.py</span> &middot;
    analysis, simulation and code generation are pure Python 3, no dependencies.
    Source: <a href="../">repository root</a>.
  </footer>
</div>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(build())
