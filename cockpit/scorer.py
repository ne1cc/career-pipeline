"""Deterministic, shadow-mode job description scorer & A/B group helper.

Targets Analytics Engineer, Business Intelligence Engineer (BIE), and
Data Engineer roles using an editable taxonomy and section-weighted matching.
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from typing import Any, Mapping

SCORER_CONFIG: dict[str, Any] = {
    "target_roles": [
        "Analytics Engineer",
        "Business Intelligence Engineer",
        "Data Engineer",
    ],
    "weights": {
        "required": 2.0,
        "preferred": 0.5,
    },
    "seniority_penalty": -40,
    "preferred_headers": [
        r"preferred\s+(?:qualifications|skills|experience|requirements)",
        r"nice[\s-]+to[\s-]+have",
        r"bonus(?:\s+(?:points|qualifications|skills))?",
        r"desired\s+(?:qualifications|skills|experience)",
        r"good\s+to\s+have",
        r"additional\s+(?:qualifications|skills)",
    ],
    "skills": {
        # Core (High Weight)
        "sql": {
            "tier": "core",
            "synonyms": ["sql"],
        },
        "python": {
            "tier": "core",
            "synonyms": ["python"],
        },
        "dbt": {
            "tier": "core",
            "synonyms": ["dbt"],
        },
        "dimensional_modeling": {
            "tier": "core",
            "synonyms": ["kimball", "star schema", "data warehouse", "dimensional modeling"],
        },
        "bi_tools": {
            "tier": "core",
            "synonyms": ["tableau", "power bi", "looker"],
        },
        # Cloud/Infra (Medium Weight)
        "warehouse": {
            "tier": "cloud_infra",
            "synonyms": ["snowflake", "bigquery", "redshift", "databricks", "duckdb"],
        },
        "orchestration": {
            "tier": "cloud_infra",
            "synonyms": ["airflow", "dagster", "prefect"],
        },
        "git_ci": {
            "tier": "cloud_infra",
            "synonyms": ["git", "github actions", "docker"],
        },
    },
}

_YOE_GATE_RE = re.compile(r"\b([5-9]|1[0-9])\+?\s*years?\b", re.IGNORECASE)
_SENIOR_TITLE_RE = re.compile(
    r"\b(?:staff|principal|director|lead|manager|senior|sr\.?(?!\w))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ShadowScoreResult:
    """Result of scoring a single job posting in shadow mode."""

    match_score: float
    matched_skills: list[str]
    seniority_penalty: int

    @property
    def matched_skills_json(self) -> str:
        return json.dumps(self.matched_skills)


def _compile_split_regex(headers: list[str]) -> re.Pattern[str]:
    joined = "|".join(f"(?:{h})" for h in headers)
    return re.compile(rf"(?im)^\s*(?:[#*\-•]+\s*)?(?:{joined})\s*[:\-–—]?\s*$|(?:^|\n)\s*(?:{joined})\s*:", re.IGNORECASE)


def split_jd_sections(
    description: str,
    config: Mapping[str, Any] = SCORER_CONFIG,
) -> tuple[str, str]:
    """Split job description into `(required_text, preferred_text)`.

    Defaults all text to `required_text` if no preferred/bonus header is found.
    """
    if not description:
        return ("", "")
    split_re = _compile_split_regex(list(config["preferred_headers"]))
    match = split_re.search(description)
    if not match:
        return (description, "")
    return (description[: match.start()], description[match.start() :])


def compute_seniority_penalty(
    title: str,
    description: str,
    penalty: int = int(SCORER_CONFIG["seniority_penalty"]),
) -> int:
    """Return `penalty` (-40) if title or JD triggers a senior YoE/title gate, else 0."""
    if title and _SENIOR_TITLE_RE.search(title):
        return penalty
    if description and _YOE_GATE_RE.search(description):
        return penalty
    return 0


def score_job_description(
    title: str,
    description: str | None,
    config: Mapping[str, Any] = SCORER_CONFIG,
) -> ShadowScoreResult:
    """Score a job description deterministically on a 0-100 scale."""
    desc = description or ""
    required_text, preferred_text = split_jd_sections(desc, config=config)
    # Include title in required_text so explicit title skills (e.g. "dbt Analytics Engineer") count.
    required_haystack = f"{title}\n{required_text}".strip()

    req_weight = float(config["weights"]["required"])
    pref_weight = float(config["weights"]["preferred"])
    skills_cfg: Mapping[str, Mapping[str, Any]] = config["skills"]

    raw_points = 0.0
    matched: list[str] = []

    for canonical, spec in skills_cfg.items():
        synonyms = spec.get("synonyms", [])
        patterns = [re.compile(rf"\b{re.escape(syn)}\b", re.IGNORECASE) for syn in synonyms]
        in_required = any(p.search(required_haystack) for p in patterns)
        if in_required:
            raw_points += req_weight
            matched.append(canonical)
            continue
        if preferred_text and any(p.search(preferred_text) for p in patterns):
            raw_points += pref_weight
            matched.append(canonical)

    penalty = compute_seniority_penalty(
        title=title or "",
        description=desc,
        penalty=int(config["seniority_penalty"]),
    )

    max_raw = max(len(skills_cfg) * req_weight, 1.0)
    normalized = (raw_points / max_raw) * 100.0 + penalty
    clamped = round(max(0.0, min(100.0, normalized)), 1)

    return ShadowScoreResult(
        match_score=clamped,
        matched_skills=matched,
        seniority_penalty=penalty,
    )


def assign_ab_group(rng: random.Random | None = None) -> str:
    """Randomly assign `'control'` or `'scored'` with a 50/50 split."""
    generator = rng or random
    return generator.choice(("control", "scored"))
