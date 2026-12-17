"""Reporter and critic agents.

The reporter turns analysis artifacts into ``facts.json`` (every number the report may
use) and a markdown brief. Tables are rendered straight from the facts. The executive
summary is written by a template, or by an LLM when one is configured, in a
draft -> critique -> revise loop: any number the critic cannot find in the facts is sent
back to the model, and after two failed revisions the template is used instead. So an
LLM can make the brief read better but can never put an invented figure in it.
"""

from __future__ import annotations

import io
import json
from typing import Any

from ..core import Agent, AgentContext, AgentOutput, Inputs, QualityGateError
from ..grounding import check_grounding
from ..llm import LLMUnavailable, NullLLM

# ------------------------------------------------------------------ formatting


def fmt_int(n: float | int) -> str:
    return f"{int(round(n)):,}"


def fmt_pct(x: float, digits: int = 1) -> str:
    return f"{100 * x:.{digits}f}%"


def fmt_money(x: float | None) -> str:
    if not x:
        return "n/a"
    if x >= 1e9:
        return f"${x / 1e9:.2f} billion"
    if x >= 1e6:
        return f"${x / 1e6:.1f} million"
    return f"${fmt_int(x)}"


# ------------------------------------------------------------------ facts


def build_facts(inputs: Inputs) -> dict[str, Any]:
    monthly = inputs.get("monthly_totals")
    spikes = inputs.get("spikes")
    model = inputs.get("relief_model")
    profiles = inputs.get("company_profiles")
    linked = inputs.get("linked_companies")
    quality = inputs.get("quality_report")
    actions = inputs.get("enforcement_actions")
    coverage = inputs.get("collection_coverage")

    total = sum(m["complaints"] for m in monthly)
    by_month = {m["month"]: m["complaints"] for m in monthly}
    months = sorted(by_month)
    last12 = sum(by_month[m] for m in months[-12:])
    prev12 = sum(by_month[m] for m in months[-24:-12]) if len(months) >= 24 else None
    top = profiles[0] if profiles else None
    top5_share = sum(p["complaints"] for p in profiles[:5]) / total if total else 0.0
    return {
        "window": {
            "first_month": months[0] if months else None,
            "last_month": months[-1] if months else None,
            "months": len(months),
        },
        "complaints": {
            "total": total,
            "available_in_api": sum(c["available"] for c in coverage),
            "last_12_months": last12,
            "prior_12_months": prev12,
            "yoy_change_pct": round(100 * (last12 - prev12) / prev12, 1) if prev12 else None,
            "peak_month": max(by_month, key=lambda m: by_month[m]) if by_month else None,
            "peak_month_count": max(by_month.values()) if by_month else None,
            "top5_company_share": round(top5_share, 4),
        },
        "top_company": {
            "name": top["company"],
            "complaints": top["complaints"],
            "share": round(top["complaints"] / total, 4) if total else 0.0,
        }
        if top
        else None,
        "spikes": {
            "count": len(spikes),
            "companies": len({s["entity"] for s in spikes}),
            "list": spikes[:10],
        },
        "relief_model": model,
        "companies": profiles,
        "enforcement": {
            "actions_indexed": len(actions),
            "companies_linked": len(linked),
            "linked_penalties_usd": sum(p["total_penalties_usd"] for p in linked),
        },
        "data_quality": {
            k: quality[k]
            for k in (
                "input_rows",
                "valid_rows",
                "quarantined",
                "duplicates_removed",
                "invalid_rate",
            )
        },
    }


def template_summary(f: dict[str, Any]) -> str:
    c = f["complaints"]
    parts = [
        f"Consumers filed {fmt_int(c['total'])} complaints about money transfers, payment "
        f"apps and virtual currency between {f['window']['first_month']} and "
        f"{f['window']['last_month']}."
    ]
    if c["yoy_change_pct"] is not None:
        direction = "up" if c["yoy_change_pct"] >= 0 else "down"
        parts.append(
            f"The latest twelve months had {fmt_int(c['last_12_months'])}, "
            f"{direction} {abs(c['yoy_change_pct']):.1f}% on the twelve before."
        )
    if f["top_company"]:
        t = f["top_company"]
        parts.append(
            f"{t['name']} drew the most ({fmt_int(t['complaints'])}, "
            f"{fmt_pct(t['share'])} of all), and five companies account for "
            f"{fmt_pct(c['top5_company_share'])}."
        )
    s = f["spikes"]
    if s["count"]:
        first = s["list"][0]
        parts.append(
            f"The detector flagged {s['count']} company-month spikes across "
            f"{s['companies']} companies; the sharpest was {first['entity']} in "
            f"{first['month']}, at {fmt_int(first['count'])} complaints, "
            f"{first['ratio']:.1f}x its usual month."
        )
    m = f["relief_model"]
    if m.get("status") == "ok":
        parts.append(
            f"Only {fmt_pct(m['base_rate'])} of recent complaints ended in money "
            f"back; the model ranks complaints so that the top tenth get relief at "
            f"{fmt_pct(m['top_decile_relief_rate'])}, a {m['top_decile_lift']:.1f}x "
            f"lift (ROC-AUC {m['roc_auc']:.3f} on months it never saw)."
        )
    e = f["enforcement"]
    if e["companies_linked"]:
        parts.append(
            f"{e['companies_linked']} of the complained-about companies also appear "
            f"in CFPB enforcement actions, with "
            f"{fmt_money(e['linked_penalties_usd'])} in civil penalties between them."
        )
    return " ".join(parts)


def render_brief(f: dict[str, Any], summary: str, charts: list[str]) -> str:
    lines = [
        "# Payments complaint radar",
        "",
        f'_CFPB Consumer Complaint Database, product "Money transfer, virtual currency, or '
        f'money service", {f["window"]["first_month"]} to {f["window"]["last_month"]}. '
        f"Generated by DataHound; every figure below is in `facts.json`._",
        "",
        "## Summary",
        "",
        summary,
        "",
    ]
    lines += [f"![{c}]({c})" for c in charts] + [""]
    if f["spikes"]["list"]:
        lines += [
            "## Complaint spikes",
            "",
            "| Company | Month | Complaints | Usual month | Ratio | Main issue |",
            "|---|---|---:|---:|---:|---|",
        ]
        for s in f["spikes"]["list"]:
            lines.append(
                f"| {s['entity']} | {s['month']} | {fmt_int(s['count'])} | "
                f"{fmt_int(s['baseline_median'])} | {s['ratio']:.1f}x | "
                f"{s.get('top_issue') or ''} |"
            )
        lines.append("")
    lines += [
        "## Most complained-about companies",
        "",
        "| Company | Complaints | Last 6 vs prior 6 | Money back | On time | Enforcement |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for p in f["companies"]:
        growth = "n/a" if p["growth_pct"] is None else f"{p['growth_pct']:+.1f}%"
        relief = "n/a" if p["relief_rate"] is None else fmt_pct(p["relief_rate"])
        timely = "n/a" if p["timely_rate"] is None else fmt_pct(p["timely_rate"])
        enf = (
            "; ".join(
                f"[{a['date'] or 'n.d.'}]({a['url']}) {fmt_money(a['civil_penalty_usd'])}"
                for a in p["enforcement_actions"][:2]
            )
            or ""
        )
        lines.append(
            f"| {p['company']} | {fmt_int(p['complaints'])} | {growth} | {relief} | "
            f"{timely} | {enf} |"
        )
    m = f["relief_model"]
    lines += ["", "## Who gets money back", ""]
    if m.get("status") == "ok":
        lines += [
            f"Logistic regression on what is known at filing time (issue, sub-issue, product, "
            f"state, channel, company). Trained on {m['train_months']}, tested on "
            f"{m['test_months']} ({fmt_int(m['test_rows'])} complaints it never saw).",
            "",
            "| Metric | Model | Company-only baseline |",
            "|---|---:|---:|",
            f"| ROC-AUC | {m['roc_auc']:.3f} | {m['baseline_company_prior_roc_auc']:.3f} |",
            f"| PR-AUC | {m['pr_auc']:.3f} | {m['baseline_company_prior_pr_auc']:.3f} |",
            f"| Relief rate, top tenth | {fmt_pct(m['top_decile_relief_rate'])} | |",
            f"| Relief rate, all | {fmt_pct(m['base_rate'])} | |",
            "",
            "Strongest signals for relief: " + "; ".join(m["top_positive_features"][:5]) + ".",
        ]
    else:
        lines.append(f"Model skipped: {m.get('reason')}.")
    q = f["data_quality"]
    lines += [
        "",
        "## Data quality",
        "",
        f"{fmt_int(q['input_rows'])} rows collected, {fmt_int(q['valid_rows'])} passed "
        f"validation, {fmt_int(q['quarantined'])} quarantined, "
        f"{fmt_int(q['duplicates_removed'])} duplicates removed. "
        f"{f['enforcement']['actions_indexed']} enforcement actions indexed.",
        "",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ charts


def render_charts(
    f: dict[str, Any], monthly: list[dict[str, Any]], spikes: list[dict[str, Any]]
) -> dict[str, bytes]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out: dict[str, bytes] = {}
    fig, ax = plt.subplots(figsize=(9, 3.6), dpi=110)
    xs = [m["month"] for m in monthly]
    ys = [m["complaints"] for m in monthly]
    ax.plot(xs, ys, color="#2a6fdb", linewidth=2)
    ax.fill_between(xs, ys, color="#2a6fdb", alpha=0.08)
    ax.set_title("Payments complaints per month (CFPB)", loc="left", fontsize=11)
    ax.set_xticks(xs[:: max(1, len(xs) // 8)])
    ax.tick_params(axis="x", labelsize=8)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    out["monthly.png"] = buf.getvalue()

    top = f["companies"][:8][::-1]
    if top:
        fig, ax = plt.subplots(figsize=(9, 3.8), dpi=110)
        names = [p["company"][:38] for p in top]
        colors = ["#d9480f" if p["spike_months"] else "#868e96" for p in top]
        ax.barh(names, [p["complaints"] for p in top], color=colors)
        ax.set_title(
            "Most complained-about companies (orange = flagged spike)", loc="left", fontsize=11
        )
        ax.tick_params(axis="y", labelsize=8)
        ax.spines[["top", "right"]].set_visible(False)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        plt.close(fig)
        out["companies.png"] = buf.getvalue()
    return out


# ------------------------------------------------------------------ agents

SYSTEM = (
    "You write short, plain-English briefs for a payments risk team. Use only numbers that "
    "appear in the JSON facts you are given, rounded as you like but never invented, "
    "combined or computed. No preamble, no headings, one paragraph of at most 140 words."
)


async def write_summary(
    llm: Any, facts: dict[str, Any], max_revisions: int = 2
) -> tuple[str, dict[str, Any]]:
    """Draft -> critique -> revise. Returns (summary, metrics)."""
    fallback = template_summary(facts)
    if llm is None or isinstance(llm, NullLLM):
        return fallback, {"writer": "template", "drafts": 0}
    prompt = "Facts:\n" + json.dumps(facts, default=str) + "\n\nWrite the executive summary."
    history: list[dict[str, Any]] = []
    for attempt in range(1, max_revisions + 2):
        try:
            draft = (await llm.complete(SYSTEM, prompt, max_tokens=800)).strip()
        except LLMUnavailable as exc:
            return fallback, {"writer": "template", "llm_error": str(exc), "drafts": attempt - 1}
        report = check_grounding(draft, facts)
        history.append({"attempt": attempt, **report.to_dict()})
        if not report.ungrounded and draft:
            return draft, {
                "writer": getattr(llm, "name", "llm"),
                "drafts": attempt,
                "critique": history,
            }
        prompt += (
            f"\n\nYour draft:\n{draft}\n\nThese figures are not in the facts: "
            f"{', '.join(report.ungrounded)}. Rewrite using only figures from the facts."
        )
    return fallback, {
        "writer": "template (LLM drafts failed grounding)",
        "drafts": len(history),
        "critique": history,
    }


class Reporter(Agent):
    name = "reporter"
    version = "2"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        facts = build_facts(inputs)
        summary, meta = await write_summary(
            ctx.llm, facts, int(self.params.get("max_revisions", 2))
        )
        charts = render_charts(facts, inputs.get("monthly_totals"), inputs.get("spikes"))
        brief = render_brief(facts, summary, list(charts))
        return AgentOutput(
            artifacts={"facts": facts, "brief": brief, **charts},
            metrics={
                "summary_writer": meta["writer"],
                "summary_drafts": meta["drafts"],
                "critique": meta.get("critique", []),
            },
        )


class Critic(Agent):
    """Independent audit of the final brief: every number must trace back to the facts."""

    name = "critic"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        report = check_grounding(inputs.get("brief"), inputs.get("facts")).to_dict()
        minimum = float(self.params.get("min_score", 1.0))
        report["passed"] = report["score"] >= minimum
        if not report["passed"]:
            raise QualityGateError(
                f"brief grounding {report['score']:.2%} < {minimum:.0%}: {report['ungrounded'][:5]}"
            )
        return AgentOutput(artifacts={"critic_report": report}, metrics=report)
