"""Validator agent: typed schema, normalisation, de-duplication and a quality gate.

Bad rows are quarantined with the reason, not silently dropped, and the run stops
(``QualityGateError``) if the batch as a whole looks wrong: too few rows, too many
invalid rows, or a key column mostly empty. Downstream agents only ever see data that
passed the contract.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ValidationError, field_validator

from ..core import Agent, AgentContext, AgentOutput, Inputs, QualityGateError
from ..text import company_key

RELIEF = "Closed with monetary relief"


class Complaint(BaseModel):
    complaint_id: str
    date_received: date
    product: str
    sub_product: str | None = None
    issue: str
    sub_issue: str | None = None
    company: str
    state: str | None = None
    company_response: str | None = None
    timely: bool | None = None
    submitted_via: str | None = None
    tags: str | None = None

    @field_validator("complaint_id", mode="before")
    @classmethod
    def _id(cls, v: Any) -> str:
        if v is None or str(v).strip() == "":
            raise ValueError("missing complaint_id")
        return str(v).strip()

    @field_validator("date_received", mode="before")
    @classmethod
    def _date(cls, v: Any) -> Any:
        return v[:10] if isinstance(v, str) else v  # "2025-08-21T12:00:00-05:00"

    @field_validator("company", "issue", "product", mode="before")
    @classmethod
    def _required_text(cls, v: Any) -> str:
        if v is None or not str(v).strip():
            raise ValueError("empty")
        return " ".join(str(v).split())

    @field_validator(
        "state",
        "sub_product",
        "sub_issue",
        "company_response",
        "submitted_via",
        "tags",
        mode="before",
    )
    @classmethod
    def _optional_text(cls, v: Any) -> str | None:
        if v is None:
            return None
        s = " ".join(str(v).split())
        return s or None

    @field_validator("timely", mode="before")
    @classmethod
    def _timely(cls, v: Any) -> bool | None:
        if isinstance(v, bool) or v is None:
            return v
        return {"yes": True, "no": False}.get(str(v).strip().lower())


def validate_complaints(
    rows: list[dict[str, Any]], today: date | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Return (clean rows, quarantined rows, report)."""
    today = today or date.today()
    clean: dict[str, dict[str, Any]] = {}
    quarantine: list[dict[str, Any]] = []
    duplicates = 0
    for raw in rows:
        try:
            c = Complaint.model_validate(raw)
        except ValidationError as exc:
            reasons = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            quarantine.append({"row": raw, "reason": reasons})
            continue
        if c.date_received > today:
            quarantine.append({"row": raw, "reason": "date_received in the future"})
            continue
        if c.complaint_id in clean:
            duplicates += 1
            continue
        row = c.model_dump()
        row["date_received"] = c.date_received.isoformat()
        row["month"] = c.date_received.isoformat()[:7]
        row["company_key"] = company_key(c.company)
        row["state"] = (c.state or "").upper() or None
        row["monetary_relief"] = (
            None
            if not c.company_response or c.company_response.lower() == "in progress"
            else c.company_response == RELIEF
        )
        clean[c.complaint_id] = row
    out = sorted(clean.values(), key=lambda r: (r["date_received"], r["complaint_id"]))
    n = len(rows)
    report = {
        "input_rows": n,
        "valid_rows": len(out),
        "quarantined": len(quarantine),
        "duplicates_removed": duplicates,
        "invalid_rate": round(len(quarantine) / n, 4) if n else 0.0,
        "null_rate": {
            col: round(sum(1 for r in out if r.get(col) in (None, "")) / len(out), 4)
            for col in ("state", "sub_issue", "company_response", "timely")
        }
        if out
        else {},
        "quarantine_reasons": _top_reasons(quarantine),
    }
    return out, quarantine, report


def _top_reasons(quarantine: list[dict[str, Any]], k: int = 5) -> dict[str, int]:
    counts: dict[str, int] = {}
    for q in quarantine:
        counts[q["reason"]] = counts.get(q["reason"], 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1])[:k])


class Validator(Agent):
    name = "validator"
    version = "2"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        rows = inputs.get("complaints_raw")
        clean, quarantine, report = validate_complaints(rows)
        min_rows = int(self.params.get("min_rows", 1000))
        max_invalid = float(self.params.get("max_invalid_rate", 0.02))
        max_null = float(self.params.get("max_response_null_rate", 0.2))
        problems = []
        if len(clean) < min_rows:
            problems.append(f"only {len(clean)} valid rows (< {min_rows})")
        if report["invalid_rate"] > max_invalid:
            problems.append(f"invalid rate {report['invalid_rate']:.2%} > {max_invalid:.0%}")
        if report["null_rate"].get("company_response", 0) > max_null:
            problems.append("company_response mostly missing")
        report["gate"] = "failed" if problems else "passed"
        report["problems"] = problems
        if problems:
            raise QualityGateError("; ".join(problems))
        return AgentOutput(
            artifacts={"complaints": clean, "quarantine": quarantine, "quality_report": report},
            metrics={
                k: report[k]
                for k in (
                    "input_rows",
                    "valid_rows",
                    "quarantined",
                    "duplicates_removed",
                    "invalid_rate",
                    "gate",
                )
            },
        )
