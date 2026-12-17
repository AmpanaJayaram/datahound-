"""Analysis agents: complaint-spike detection, a relief model, and enforcement linking."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from ..core import Agent, AgentContext, AgentOutput, Inputs

# ------------------------------------------------------------------ spike detection


def monthly_counts(rows: list[dict[str, Any]], key: str = "company") -> pd.DataFrame:
    """Wide table: one row per month (complete calendar), one column per entity."""
    df = pd.DataFrame(rows, columns=["month", key])
    table = df.groupby(["month", key]).size().unstack(fill_value=0).sort_index()
    if table.empty:
        return table
    months = pd.period_range(table.index[0], table.index[-1], freq="M").astype(str)
    return table.reindex(months, fill_value=0)


def detect_spikes(
    counts: pd.DataFrame,
    window: int = 12,
    min_history: int = 6,
    z_threshold: float = 3.5,
    min_count: int = 20,
    min_ratio: float = 1.5,
) -> list[dict[str, Any]]:
    """Flag entity-months far above that entity's own recent history.

    Uses a robust z-score, 0.6745 * (x - median) / MAD, over the previous ``window``
    months. Median and MAD are not dragged upward by earlier spikes the way mean and
    standard deviation are, so one bad month does not hide the next. ``min_count`` and
    ``min_ratio`` stop tiny companies (3 complaints -> 9) from dominating the list.
    """
    flags: list[dict[str, Any]] = []
    values = counts.to_numpy(dtype=float)
    months = list(counts.index)
    for j, entity in enumerate(counts.columns):
        series = values[:, j]
        for i in range(min_history, len(series)):
            hist = series[max(0, i - window) : i]
            x = series[i]
            med = float(np.median(hist))
            mad = float(np.median(np.abs(hist - med)))
            scale = mad if mad > 0 else max(1.0, 0.1 * med)  # flat history: avoid /0
            z = 0.6745 * (x - med) / scale
            ratio = x / max(med, 1.0)
            if z >= z_threshold and x >= min_count and ratio >= min_ratio:
                flags.append(
                    {
                        "entity": entity,
                        "month": months[i],
                        "count": int(x),
                        "baseline_median": med,
                        "ratio": round(ratio, 2),
                        "robust_z": round(z, 2),
                    }
                )
    return sorted(flags, key=lambda f: (-f["robust_z"], f["month"]))


def detect_spikes_meanstd(
    counts: pd.DataFrame,
    window: int = 12,
    min_history: int = 6,
    z_threshold: float = 3.0,
    min_count: int = 20,
) -> list[dict[str, Any]]:
    """The textbook baseline (mean and standard deviation), kept for the benchmark."""
    flags = []
    values = counts.to_numpy(dtype=float)
    for j, entity in enumerate(counts.columns):
        series = values[:, j]
        for i in range(min_history, len(series)):
            hist = series[max(0, i - window) : i]
            sd = float(hist.std()) or 1.0
            z = (series[i] - float(hist.mean())) / sd
            if z >= z_threshold and series[i] >= min_count:
                flags.append({"entity": entity, "month": counts.index[i], "count": int(series[i])})
    return flags


class SpikeDetector(Agent):
    name = "spike_detector"
    version = "2"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        rows = inputs.get("complaints")
        drop_last = int(self.params.get("drop_last_months", 1))
        counts = monthly_counts(rows)
        totals = counts.sum(axis=1)
        if drop_last:  # the newest month is still filling in (complaints publish late)
            counts = counts.iloc[:-drop_last]
        keep = counts.sum().sort_values(ascending=False)
        keep = keep[keep >= int(self.params.get("min_company_total", 100))].index
        spikes = detect_spikes(
            counts[keep],
            window=int(self.params.get("window", 12)),
            min_history=int(self.params.get("min_history", 6)),
            z_threshold=float(self.params.get("z_threshold", 3.5)),
            min_count=int(self.params.get("min_count", 20)),
            min_ratio=float(self.params.get("min_ratio", 1.5)),
        )
        df = pd.DataFrame(rows)
        for s in spikes:  # what drove each spike: the most common issue that month
            sub = df[(df["company"] == s["entity"]) & (df["month"] == s["month"])]
            top = sub["issue"].value_counts()
            s["top_issue"] = str(top.index[0]) if len(top) else None
            s["top_issue_share"] = round(float(top.iloc[0] / len(sub)), 3) if len(top) else None
        monthly = [{"month": m, "complaints": int(v)} for m, v in totals.items()]
        return AgentOutput(
            artifacts={"spikes": spikes, "monthly_totals": monthly},
            metrics={
                "companies_scanned": len(keep),
                "months": len(counts),
                "spikes": len(spikes),
                "companies_with_spikes": len({s["entity"] for s in spikes}),
            },
        )


# ------------------------------------------------------------------ relief model

FEATURES = [
    "issue",
    "sub_issue",
    "sub_product",
    "state",
    "submitted_via",
    "company_top",
    "timely",
    "tags",
]


def _prepare(rows: list[dict[str, Any]], top_companies: int) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df = df[df["monetary_relief"].notna()].copy()
    df["y"] = df["monetary_relief"].astype(bool).astype(int)
    top = df["company"].value_counts().index[:top_companies]
    df["company_top"] = df["company"].where(df["company"].isin(top), "OTHER")
    for col in FEATURES:
        df[col] = df[col].fillna("NA").astype(str)
    return df.sort_values("date_received")


def train_relief_model(
    rows: list[dict[str, Any]],
    test_share: float = 0.2,
    top_companies: int = 60,
    min_rows: int = 2000,
) -> dict[str, Any]:
    """Predict "Closed with monetary relief" from what is known when a complaint is filed.

    The split is by time (train on older months, test on the newest), so the score is
    what you would get deploying the model on next month's complaints.
    """
    from sklearn.compose import ColumnTransformer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score, roc_auc_score
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import OneHotEncoder

    df = _prepare(rows, top_companies)
    if len(df) < min_rows or df["y"].nunique() < 2:
        return {"status": "skipped", "reason": f"{len(df)} labelled rows", "rows": len(df)}
    months = sorted(df["month"].unique())
    cut = months[max(1, int(len(months) * (1 - test_share)))]
    train, test = df[df["month"] < cut], df[df["month"] >= cut]
    if train["y"].nunique() < 2 or test["y"].nunique() < 2:
        return {"status": "skipped", "reason": "one class in a split", "rows": len(df)}

    model = Pipeline(
        [
            (
                "onehot",
                ColumnTransformer(
                    [("cat", OneHotEncoder(handle_unknown="ignore", min_frequency=20), FEATURES)]
                ),
            ),
            ("clf", LogisticRegression(max_iter=2000)),
        ]
    )
    model.fit(train[FEATURES], train["y"])
    p = model.predict_proba(test[FEATURES])[:, 1]

    # baseline: each company's historical relief rate, nothing else
    prior = train.groupby("company_top")["y"].mean()
    p_base = test["company_top"].map(prior).fillna(train["y"].mean()).to_numpy()

    y = test["y"].to_numpy()
    k = max(1, len(y) // 10)
    top_decile = y[np.argsort(-p)[:k]].mean()
    names = model.named_steps["onehot"].get_feature_names_out()
    coefs = model.named_steps["clf"].coef_[0]
    order = np.argsort(-coefs)

    def label(n: str) -> str:
        n = n.removeprefix("cat__")
        for feat in sorted(FEATURES, key=len, reverse=True):
            if n.startswith(feat + "_"):
                name = "company" if feat == "company_top" else feat.replace("_", " ")
                return f"{name} = {n[len(feat) + 1 :]}"
        return n

    return {
        "status": "ok",
        "train_rows": len(train),
        "test_rows": len(test),
        "train_months": f"{months[0]} to {train['month'].max()}",
        "test_months": f"{cut} to {months[-1]}",
        "base_rate": round(float(y.mean()), 4),
        "roc_auc": round(float(roc_auc_score(y, p)), 4),
        "pr_auc": round(float(average_precision_score(y, p)), 4),
        "baseline_company_prior_roc_auc": round(float(roc_auc_score(y, p_base)), 4),
        "baseline_company_prior_pr_auc": round(float(average_precision_score(y, p_base)), 4),
        "top_decile_relief_rate": round(float(top_decile), 4),
        "top_decile_lift": round(float(top_decile / max(y.mean(), 1e-9)), 2),
        "top_positive_features": [label(names[i]) for i in order[:8]],
        "top_negative_features": [label(names[i]) for i in order[::-1][:5]],
    }


class ReliefModel(Agent):
    name = "relief_model"
    version = "2"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        result = train_relief_model(
            inputs.get("complaints"), test_share=float(self.params.get("test_share", 0.2))
        )
        metrics = {k: v for k, v in result.items() if not isinstance(v, list)}
        return AgentOutput(artifacts={"relief_model": result}, metrics=metrics)


# ------------------------------------------------------------------ enforcement linking


class EnforcementLinker(Agent):
    """Builds one profile per heavily complained-about company and attaches its
    enforcement history, so the report can say "this company is spiking *and* has been
    fined before"."""

    name = "enforcement_linker"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        df = pd.DataFrame(inputs.get("complaints"))
        spikes = inputs.get("spikes")
        decisions = {d["url"]: d for d in inputs.get("scout_decisions")}
        details = inputs.get("enforcement_details") if inputs.has("enforcement_details") else []
        top_n = int(self.params.get("top_companies", 15))

        months = sorted(df["month"].unique())
        recent, before = months[-6:], months[-12:-6]
        actions_by_company: dict[str, list[dict[str, Any]]] = {}
        for d in details:
            dec = decisions.get(d["url"])
            if dec and dec.get("matched_company"):
                actions_by_company.setdefault(dec["matched_company"], []).append(
                    {
                        "title": d["title"],
                        "date": d.get("initial_filing_date") or dec.get("date_filed"),
                        "url": d["url"],
                        "civil_penalty_usd": d.get("civil_penalty_usd"),
                        "redress_usd": d.get("redress_usd"),
                        "status": d.get("status"),
                    }
                )

        profiles = []
        for company, g in df.groupby("company"):
            labelled = g[g["monetary_relief"].notna()]
            n_recent = int(g["month"].isin(recent).sum())
            n_before = int(g["month"].isin(before).sum())
            actions = sorted(
                actions_by_company.get(company, []), key=lambda a: a["date"] or "", reverse=True
            )
            profiles.append(
                {
                    "company": company,
                    "complaints": len(g),
                    "last_6_months": n_recent,
                    "prior_6_months": n_before,
                    "growth_pct": round(100 * (n_recent - n_before) / n_before, 1)
                    if n_before
                    else None,
                    "relief_rate": round(float(labelled["monetary_relief"].astype(bool).mean()), 4)
                    if len(labelled)
                    else None,
                    "timely_rate": round(float(g["timely"].dropna().astype(bool).mean()), 4)
                    if g["timely"].notna().any()
                    else None,
                    "top_issue": str(g["issue"].value_counts().index[0]),
                    "spike_months": sorted(s["month"] for s in spikes if s["entity"] == company),
                    "enforcement_actions": actions,
                    "total_penalties_usd": sum(a["civil_penalty_usd"] or 0 for a in actions),
                }
            )
        profiles.sort(key=lambda p: -p["complaints"])
        linked = [p for p in profiles if p["enforcement_actions"]]
        return AgentOutput(
            artifacts={"company_profiles": profiles[:top_n], "linked_companies": linked},
            metrics={
                "companies": len(profiles),
                "with_enforcement": len(linked),
                "top_with_enforcement": sum(
                    1 for p in profiles[:top_n] if p["enforcement_actions"]
                ),
            },
        )
