"""HTML report and SVG timeline rendering.

Everything here is self-contained: one HTML file with an inline stylesheet and
inline SVG, so a report can be attached to a ticket, committed next to the
model, or opened on a machine with no network.  No JavaScript, no assets.
"""

from __future__ import annotations

import hashlib
import html
import json
from datetime import datetime, timezone
from typing import Dict, List, Optional

from . import advisor as advisor_mod
from . import sim as sim_mod
from .model import Model
from .rta import Analysis

COLORS = {
    "cpu": "#4f9cf9",
    "cs": "#f5a524",
    "blocked": "#ef4444",
    "isr": "#a855f7",
    "overhead": "#64748b",
}


def fmt_us(value: Optional[int]) -> str:
    if value is None:
        return "n/a"
    if value < 0:
        return "unbounded"
    if value >= 10_000:
        return f"{value/1000:.2f} ms"
    return f"{value:,} us"


def _pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value*100:.1f}%"


def model_hash(model: Model) -> str:
    payload = json.dumps(model.to_dict(), sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


# --------------------------------------------------------------------------
# timeline
# --------------------------------------------------------------------------


def timeline_svg(
    model: Model,
    result: sim_mod.SimulationResult,
    window_us: Optional[int] = None,
    width: int = 960,
    row_h: int = 24,
) -> str:
    left, right, top, bottom = 168, 16, 26, 46
    rows = [t.name for t in model.tasks_by_priority()]
    for isr in model.isrs:
        if isr.mode == "handler":
            rows.insert(0, isr.name)
    if window_us is None:
        window_us = _default_window(model, result)
    window_us = max(1, window_us)

    plot_w = width - left - right
    height = top + row_h * len(rows) + bottom

    def x(t: int) -> float:
        return left + min(plot_w, max(0.0, (t / window_us) * plot_w))

    parts: List[str] = []
    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="Schedule timeline">'
    )
    parts.append(
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#0b1220" rx="10"/>'
    )

    # row labels and grid
    for idx, name in enumerate(rows):
        y = top + idx * row_h
        fill = "#0f172a" if idx % 2 == 0 else "#0d1526"
        parts.append(f'<rect x="{left}" y="{y}" width="{plot_w}" height="{row_h}" fill="{fill}"/>')
        parts.append(
            f'<text x="{left - 10}" y="{y + row_h*0.68}" fill="#cbd5f5" font-size="12" '
            f'font-family="ui-monospace,SFMono-Regular,Menlo,monospace" '
            f'text-anchor="end">{html.escape(name)}</text>'
        )

    # time grid
    steps = 8
    for k in range(steps + 1):
        t = int(window_us * k / steps)
        gx = x(t)
        parts.append(
            f'<line x1="{gx:.1f}" y1="{top}" x2="{gx:.1f}" y2="{top + row_h*len(rows)}" '
            f'stroke="#1e293b" stroke-width="1"/>'
        )
        label = f"{t/1000:.1f} ms" if window_us >= 5_000 else f"{t} us"
        parts.append(
            f'<text x="{gx:.1f}" y="{top + row_h*len(rows) + 16}" fill="#64748b" '
            f'font-size="10" font-family="ui-monospace,monospace" '
            f'text-anchor="middle">{label}</text>'
        )

    row_index = {name: idx for idx, name in enumerate(rows)}
    for interval in result.intervals:
        if interval.entity not in row_index:
            continue
        if interval.start >= window_us:
            continue
        start, end = interval.start, min(interval.end, window_us)
        if end <= start:
            end = start + 1
        idx = row_index[interval.entity]
        y = top + idx * row_h + 4
        h = row_h - 8
        color = COLORS.get(interval.kind, "#94a3b8")
        w = max(1.0, x(end) - x(start))
        tooltip = (
            f"{interval.entity} {interval.kind} {interval.start}-{interval.end} us "
            f"({interval.length} us)"
        )
        if interval.kind == "blocked":
            parts.append(
                f'<rect x="{x(start):.1f}" y="{y}" width="{w:.1f}" height="{h}" '
                f'fill="{color}" fill-opacity="0.45" stroke="{color}" stroke-width="1" '
                f'stroke-dasharray="2 2"><title>{html.escape(tooltip)}</title></rect>'
            )
        else:
            parts.append(
                f'<rect x="{x(start):.1f}" y="{y}" width="{w:.1f}" height="{h}" '
                f'fill="{color}" rx="2"><title>{html.escape(tooltip)}</title></rect>'
            )

    # deadline markers
    for job in result.jobs:
        if job.task not in row_index:
            continue
        deadline = job.release + job.deadline
        if deadline > window_us:
            continue
        idx = row_index[job.task]
        y0 = top + idx * row_h
        missed = job.missed
        parts.append(
            f'<line x1="{x(deadline):.1f}" y1="{y0 + 2}" x2="{x(deadline):.1f}" '
            f'y2="{y0 + row_h - 2}" stroke="{"#ef4444" if missed else "#334155"}" '
            f'stroke-width="{2 if missed else 1}" stroke-dasharray="3 3"/>'
        )
        if missed:
            parts.append(
                f'<circle cx="{x(deadline):.1f}" cy="{y0 + 2}" r="3" fill="#ef4444"/>'
            )

    # legend
    legend = [
        ("cpu", "running"),
        ("cs", "critical section"),
        ("blocked", "blocked on mutex"),
        ("isr", "interrupt handler"),
    ]
    lx = left
    for kind, label in legend:
        parts.append(f'<rect x="{lx}" y="{height - 18}" width="10" height="10" fill="{COLORS[kind]}" rx="2"/>')
        parts.append(
            f'<text x="{lx + 15}" y="{height - 9}" fill="#94a3b8" font-size="11" '
            f'font-family="ui-sans-serif,system-ui,sans-serif">{label}</text>'
        )
        lx += 34 + len(label) * 6.6

    parts.append("</svg>")
    return "".join(parts)


def _default_window(model: Model, result: sim_mod.SimulationResult) -> int:
    misses = result.misses
    if misses:
        first = min(misses, key=lambda j: j.release + j.deadline)
        return int((first.release + first.deadline) * 1.35)
    shortest = min(t.period_us for t in model.tasks)
    return int(min(model.hyperperiod(), shortest * 12))


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------


def render_report(
    model: Model,
    analysis: Analysis,
    result: sim_mod.SimulationResult,
    interventions: Optional[List[advisor_mod.Intervention]] = None,
    generated: Optional[Dict[str, str]] = None,
    window_us: Optional[int] = None,
    version: str = "1.0.0",
) -> str:
    interventions = interventions or []
    verdict = analysis.verdict
    badge_class = {"PASS": "ok", "FAIL": "bad", "OVERLOADED": "warn"}[verdict]
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    rows = []
    for t in analysis.tasks:
        state = "ok" if t.schedulable else "bad"
        rows.append(
            "<tr>"
            f"<td class='mono'>{html.escape(t.name)}</td>"
            f"<td class='num'>{t.priority}</td>"
            f"<td class='num'>{fmt_us(t.wcet_us)}</td>"
            f"<td class='num'>{fmt_us(t.period_us)}</td>"
            f"<td class='num'>{fmt_us(t.blocking_us)}</td>"
            f"<td class='num'>{fmt_us(t.response_us)}</td>"
            f"<td class='num'>{fmt_us(t.deadline_us)}</td>"
            f"<td class='num'>{_pct(t.margin)}</td>"
            f"<td class='{state}'>{'PASS' if t.schedulable else 'MISS'}</td>"
            "</tr>"
        )

    breakdown = []
    for t in analysis.tasks:
        total = max(1, (t.response_us or t.deadline_us))
        parts = [
            ("job", t.wcet_us, "#4f9cf9"),
            ("blocking", max(0, t.blocking_us), "#f5a524"),
            ("interference", max(0, t.interference_us), "#38bdf8"),
            ("interrupts", max(0, t.isr_us), "#a855f7"),
            ("dispatcher", max(0, t.overhead_us), "#64748b"),
        ]
        bars = "".join(
            f'<span class="seg" style="width:{(value/total)*100:.2f}%;background:{color}" '
            f'title="{label}: {value} us"></span>'
            for label, value, color in parts
            if value > 0
        )
        breakdown.append(
            f'<div class="bd-row"><div class="bd-name mono">{html.escape(t.name)}</div>'
            f'<div class="bd-bar">{bars}</div>'
            f'<div class="bd-val mono">{fmt_us(t.response_us)}</div></div>'
        )

    warnings = "".join(f"<li>{html.escape(w)}</li>" for w in analysis.warnings) or "<li>none</li>"

    rec = advisor_mod.recommended(interventions)
    cards = []
    for item in interventions:
        state = "ok" if item.passes else "bad"
        label = "feasible" if item.passes else "insufficient"
        detail = "".join(f"<li class='mono'>{html.escape(line)}</li>" for line in item.details)
        cards.append(
            f"<div class='card'><div class='card-head'><strong>{html.escape(item.title)}</strong>"
            f"<span class='tag {state}'>{label}</span></div>"
            f"<p class='sub'>{html.escape(item.summary)}</p>"
            f"<ul>{detail}</ul></div>"
        )
    fix_html = ""
    if interventions:
        lead = (
            f"<p>Recommended: <strong class='ok'>{html.escape(rec.title)}</strong> - the first "
            "intervention that makes every deadline fit.</p>"
            if rec is not None
            else "<p class='bad'>No single intervention makes this workload feasible; the budgets "
            "below say how far the design is from fitting.</p>"
        )
        fix_html = "<section><h2>Fix</h2>" + lead + "".join(cards) + "</section>"

    artefact_html = ""
    if generated:
        names = "".join(f"<li class='mono'>{html.escape(name)}</li>" for name in generated)
        snippet = generated.get("schedproof_config.h", "")
        snippet_lines = "\n".join(snippet.splitlines()[28:52])
        artefact_html = (
            "<section><h2>QNX artefacts</h2>"
            f"<p>Generated for <span class='mono'>{html.escape(model.target)}</span>, "
            f"QNX {html.escape(model.qnx_version)}:</p><ul>{names}</ul>"
            "<p>Each thread is created with <span class='mono'>PTHREAD_EXPLICIT_SCHED</span> and the "
            "planned policy/priority, mutexes get <span class='mono'>PTHREAD_PRIO_INHERIT</span> "
            "(or <span class='mono'>PTHREAD_PRIO_PROTECT</span> with a ceiling), and interrupt "
            "sources are attached with <span class='mono'>InterruptAttachEvent()</span> so their "
            "work runs in a thread at a priority the analysis can account for.</p>"
            f"<pre class='code mono'>{html.escape(snippet_lines)}</pre>"
            "</section>"
        )

    timeline_window = window_us or _default_window(model, result)
    svg = timeline_svg(model, result, window_us=timeline_window)

    inv = sim_mod.worst_inversion(result)
    inv_html = (
        f"<p>Worst priority inversion: <span class='mono'>{html.escape(inv.blocked_task)}</span> "
        f"was held up by <span class='mono'>{html.escape(inv.holder)}</span> on "
        f"<span class='mono'>{html.escape(inv.resource)}</span> for {fmt_us(inv.duration)}.</p>"
        if inv
        else "<p>No priority inversion occurred in the simulated window.</p>"
    )

    observed = result.max_response()
    observed_rows = "".join(
        f"<tr><td class='mono'>{html.escape(name)}</td><td class='num'>{fmt_us(value)}</td>"
        f"<td class='num'>{fmt_us(analysis.task(name).response_us)}</td></tr>"
        for name, value in sorted(observed.items())
        if any(t.name == name for t in analysis.tasks)
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SchedProof report &#8212; {html.escape(model.name)}</title>
<style>
:root {{ color-scheme: dark; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background:#070c16; color:#e2e8f0;
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
.wrap {{ max-width: 1040px; margin: 0 auto; padding: 40px 24px 72px; }}
.mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
header {{ display:flex; justify-content:space-between; align-items:flex-start; gap:24px;
  border-bottom:1px solid #1e293b; padding-bottom:24px; margin-bottom:32px; }}
h1 {{ font-size: 28px; margin: 0 0 6px; letter-spacing:-0.02em; }}
h2 {{ font-size: 17px; margin: 0 0 14px; color:#cbd5f5; letter-spacing:-0.01em; }}
.sub {{ color:#94a3b8; font-size: 14px; }}
.badge {{ padding: 8px 16px; border-radius: 999px; font-weight: 700; font-size: 14px; letter-spacing:.04em; }}
.badge.ok {{ background:#052e1b; color:#4ade80; border:1px solid #14532d; }}
.badge.bad {{ background:#2c0a0a; color:#f87171; border:1px solid #7f1d1d; }}
.badge.warn {{ background:#2b1d05; color:#fbbf24; border:1px solid #78350f; }}
section {{ margin-bottom: 36px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
th {{ text-align: left; font-weight: 600; color:#94a3b8; padding: 8px 10px;
  border-bottom:1px solid #1e293b; font-size:12px; text-transform:uppercase; letter-spacing:.06em; }}
td {{ padding: 8px 10px; border-bottom:1px solid #131c2e; }}
td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
td.ok {{ color:#4ade80; font-weight:600; }} td.bad {{ color:#f87171; font-weight:600; }}
p.ok {{ color:#4ade80; }} p.bad {{ color:#f87171; }}
.kpis {{ display:grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 8px; }}
.kpi {{ background:#0d1526; border:1px solid #1b2740; border-radius: 12px; padding: 16px; }}
.kpi .v {{ font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums; }}
.kpi .l {{ color:#94a3b8; font-size: 12px; margin-top: 4px; text-transform: uppercase; letter-spacing:.06em; }}
.bd-row {{ display:flex; align-items:center; gap: 12px; margin-bottom: 8px; }}
.bd-name {{ width: 190px; font-size: 12px; color:#cbd5f5; overflow:hidden; text-overflow:ellipsis; }}
.bd-bar {{ flex:1; height: 16px; background:#0d1526; border-radius: 4px; display:flex; overflow:hidden; }}
.bd-val {{ width: 92px; text-align:right; font-size: 12px; color:#94a3b8; }}
.seg {{ display:block; height:100%; }}
.card {{ background:#0d1526; border:1px solid #1b2740; border-radius:12px; padding:16px 18px; margin-bottom:12px; }}
.card-head {{ display:flex; justify-content:space-between; align-items:center; gap:12px; }}
.tag {{ font-size:11px; padding:3px 9px; border-radius:999px; letter-spacing:.04em; text-transform:uppercase; }}
.tag.ok {{ background:#052e1b; color:#4ade80; border:1px solid #14532d; }}
.tag.bad {{ background:#2c0a0a; color:#f87171; border:1px solid #7f1d1d; }}
.timeline {{ background:#0b1220; border-radius: 12px; padding: 8px; border:1px solid #16213a; }}
ul {{ margin: 8px 0 0 18px; padding:0; }} li {{ margin: 4px 0; font-size: 13px; color:#cbd5e1; }}
pre.code {{ background:#0b1220; border:1px solid #16213a; border-radius:10px; padding:16px;
  overflow-x:auto; font-size: 12px; line-height:1.5; color:#cbd5e1; }}
details {{ margin-top: 12px; }} summary {{ cursor:pointer; color:#94a3b8; font-size:13px; }}
footer {{ border-top:1px solid #1e293b; padding-top:18px; color:#64748b; font-size:12px;
  display:flex; justify-content:space-between; gap:16px; flex-wrap:wrap; }}
.two {{ display:grid; grid-template-columns: 1fr 1fr; gap: 24px; }}
@media (max-width: 760px) {{ .two, .kpis {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div>
    <h1>SchedProof &#8212; {html.escape(model.name)}</h1>
    <div class="sub">{html.escape(model.description or 'Fixed-priority QNX workload')}</div>
    <div class="sub mono" style="margin-top:8px">{html.escape(model.target)} &middot; QNX {html.escape(model.qnx_version)} &middot; model {model_hash(model)}</div>
  </div>
  <div class="badge {badge_class}">{verdict}</div>
</header>

<section class="kpis">
  <div class="kpi"><div class="v">{_pct(analysis.utilization)}</div><div class="l">thread utilisation</div></div>
  <div class="kpi"><div class="v">{_pct(analysis.isr_utilization)}</div><div class="l">interrupt load</div></div>
  <div class="kpi"><div class="v">{len(analysis.failures)}</div><div class="l">threads missing deadline</div></div>
  <div class="kpi"><div class="v">{_pct(analysis.worst_margin)}</div><div class="l">worst slack</div></div>
</section>

<section>
  <h2>Worst-case response time</h2>
  <p class="sub">R<sub>i</sub> = C<sub>i</sub> + B<sub>i</sub> + interference from higher priorities + interrupt load + dispatcher passes.
  Dispatcher overhead is modelled at {fmt_us(analysis.context_switch_us)} per preemption.</p>
  <table>
    <thead><tr><th>thread</th><th>prio</th><th>WCET</th><th>period</th><th>blocking</th>
    <th>WCRT</th><th>deadline</th><th>slack</th><th></th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</section>

<section>
  <h2>Where the time goes</h2>
  {''.join(breakdown)}
</section>

<section>
  <h2>Simulated schedule</h2>
  <div class="timeline">{svg}</div>
  <div class="two" style="margin-top:16px">
    <div>
      <p class="sub">Deadline misses in the simulated hyperperiod: <strong>{len(result.misses)}</strong></p>
      {inv_html}
    </div>
    <div>
      <table>
        <thead><tr><th>thread</th><th>observed</th><th>proved bound</th></tr></thead>
        <tbody>{observed_rows}</tbody>
      </table>
    </div>
  </div>
</section>

{fix_html}
{artefact_html}

<section>
  <h2>Model notes</h2>
  <ul>{warnings}</ul>
</section>

<footer>
  <div>SchedProof v{version} &middot; generated {timestamp}</div>
  <div class="mono">model {model_hash(model)}</div>
</footer>
</div>
</body>
</html>
"""
