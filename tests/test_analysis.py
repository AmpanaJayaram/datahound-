import numpy as np
import pandas as pd

from datahound.agents.analysis import detect_spikes, train_relief_model
from datahound.agents.validator import validate_complaints
from datahound.bench.fakesite import synth_complaints
from datahound.grounding import check_grounding, extract_numbers


def test_validator_quarantines_dedupes_and_normalises():
    rows = [
        {
            "complaint_id": "1",
            "date_received": "2025-03-04T12:00:00-05:00",
            "product": "P",
            "issue": "I",
            "company": "Block, Inc.",
            "company_response": "Closed with monetary relief",
            "timely": "Yes",
            "state": "ca",
        },
        {
            "complaint_id": "1",
            "date_received": "2025-03-04",
            "product": "P",
            "issue": "I",
            "company": "Block, Inc.",
        },
        {
            "complaint_id": "",
            "date_received": "2025-03-04",
            "product": "P",
            "issue": "I",
            "company": "X",
        },
        {
            "complaint_id": "3",
            "date_received": "not a date",
            "product": "P",
            "issue": "I",
            "company": "X",
        },
    ]
    clean, quarantine, report = validate_complaints(rows)
    assert len(clean) == 1 and len(quarantine) == 2 and report["duplicates_removed"] == 1
    row = clean[0]
    assert row["month"] == "2025-03" and row["state"] == "CA" and row["timely"] is True
    assert row["monetary_relief"] is True and row["company_key"] == "block"


def test_robust_detector_finds_spike_after_an_earlier_spike():
    rng = np.random.default_rng(0)
    series = rng.poisson(50, 30).astype(float)
    series[10] = 200  # an old spike inflates mean/std for the next year
    series[18] = 150
    counts = pd.DataFrame(
        {"acme": series}, index=pd.period_range("2024-01", periods=30, freq="M").astype(str)
    )
    months = {s["month"] for s in detect_spikes(counts)}
    assert counts.index[10] in months and counts.index[18] in months
    assert len(months) == 2


def test_relief_model_beats_company_baseline():
    from datahound.agents.validator import validate_complaints as v

    clean, _, _ = v(synth_complaints(months=24, seed=3))
    res = train_relief_model(clean)
    assert res["status"] == "ok"
    assert res["roc_auc"] > res["baseline_company_prior_roc_auc"]
    assert res["test_months"] > res["train_months"]


def test_grounding_accepts_rounding_and_catches_inventions():
    facts = {
        "total": 38289,
        "rate": 0.0897,
        "lift": 3.013,
        "penalty": 55_000_000,
        "growth_pct": -14.9,
    }
    ok = "38,289 complaints; 9.0% got relief, a 3.0x lift; $55 million in penalties; down 14.9%."
    assert check_grounding(ok, facts).ungrounded == []
    bad = "38,289 complaints; 12.0% got relief."
    assert check_grounding(bad, facts).ungrounded == ["12.0%"]
    assert [m.kind for m in extract_numbers("$1.2 billion, 4x, 30%, 7")] == [
        "money",
        "ratio",
        "pct",
        "count",
    ]
    assert extract_numbers("in 2025-11, the top 10, over 6 months, since 2024") == []
