#!/usr/bin/env python3
"""DI-03 (COL-02): Keyword Exclusion & Opportunity-Loss Assessment Sidecar.

Offline, read-only analytical pipeline that ingests:
- Sanitized DI-01 evaluation bundles (``di01_bundle.jsonl``)
- Optional pre-filter ``search_rows_*.json`` diagnostic snapshots (accurately
  parsed from raw 7-column ``cells[1..5]`` rather than legacy shifted fields)
- Optional pre-filter ``crawl_report.json`` / ``.jsonl`` exports
- Optional human relevance review CSV (``--relevance-csv``)

and emits deterministic, fail-closed sanitized outputs:
- ``di03_population.jsonl`` — unified, canonical-ID-deduplicated project table
  with explicit ``data_origin`` provenance and Policy A/B/C/D decisions
- ``di03_policy_comparison.json`` — structured Policy A/B/C/D simulation metrics,
  stratified by ``data_origin``, plus keyword effectiveness, keyword overlap
  matrix, agency distribution, budget-band distribution, procurement-method
  breakdown, and optional human-reviewed false-negative / burden metrics
- ``di03_summary.md`` — decision-ready Markdown summary for D-10 / conditional PR-C6
- ``di03_relevance_review.csv`` — sanitized human relevance review sheet covering
  excluded and policy-flipping candidate rows

Custody & Non-Conflict Guarantees:
- Zero application-code edits, zero live crawling, zero network calls, zero DB access.
- Never modifies or moves input files.
- Reuses ``egp_crawler_core``, ``egp_worker.profiles``, and ``notebooks.di01``
  read-only via import.
- Enforces DI-01's fail-closed ``verify_no_leaks`` sanitization gate on every output.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
import csv
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import Path
import re
import sys
from typing import Any, Final


def _bootstrap_repo_packages() -> None:
    """Ensure monorepo packages, worker profiles, and notebooks are importable."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        packages_dir = parent / "packages"
        if packages_dir.is_dir():
            repo_str = str(parent)
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            for pkg in ("shared-types", "crawler-core", "document-classifier"):
                src_dir = packages_dir / pkg / "src"
                if src_dir.is_dir() and str(src_dir) not in sys.path:
                    sys.path.insert(0, str(src_dir))
            worker_src = parent / "apps" / "worker" / "src"
            if worker_src.is_dir() and str(worker_src) not in sys.path:
                sys.path.insert(0, str(worker_src))
            break


_bootstrap_repo_packages()

from egp_crawler_core.canonical_id import (  # noqa: E402
    build_project_aliases,
    generate_canonical_fingerprint,
    generate_canonical_id,
)
from egp_crawler_core.invitation_rules import (  # noqa: E402
    is_discoverable_stage_status,
    is_invitation_stage_status,
    is_preliminary_pricing_status,
)
from egp_worker.profiles import PROFILE_DEFAULTS  # noqa: E402
from notebooks.di01.build_di01_bundle import (  # noqa: E402
    DEFAULT_EXCLUSION_RULES,
    SanitizationStats,
    _atomic_write_text,
    sanitize_text,
    sanitize_value,
    verify_no_leaks,
)

SCHEMA_VERSION: Final[str] = "di03.v1"
TOOL_VERSION: Final[str] = "0.1.0"

DATA_ORIGIN_PRE_FILTER: Final[str] = "pre_filter_search_row"
DATA_ORIGIN_POST_FILTER: Final[str] = "post_filter_index"
DATA_ORIGIN_DOWNLOADS_ONLY: Final[str] = "downloads_only"

_DATA_ORIGIN_PRECEDENCE: Final[dict[str, int]] = {
    DATA_ORIGIN_PRE_FILTER: 3,
    DATA_ORIGIN_POST_FILTER: 2,
    DATA_ORIGIN_DOWNLOADS_ONLY: 1,
}

# Unambiguous IT / data-system markers used by Policy B (and Policy D TOR profile)
# to allow IT-related maintenance ("บำรุงรักษา") without matching physical/civil maintenance.
IT_DATA_MARKERS: Final[tuple[str, ...]] = (
    "สารสนเทศ",
    "วิเคราะห์ข้อมูล",
    "ฐานข้อมูล",
    "ซอฟต์แวร์",
    "ระบบคอมพิวเตอร์",
    "เว็บไซต์",
    "คลาวด์",
    "คลังข้อมูล",
    "ปัญญาประดิษฐ์",
    "ระบบเครือข่าย",
    "แอปพลิเคชัน",
    "เซิร์ฟเวอร์",
    "ระบบดิจิทัล",
    "ดิจิทัล",
    "ความมั่นคงปลอดภัยไซเบอร์",
    "software",
    "database",
    "cloud",
    "data lake",
    "data warehouse",
    "machine learning",
    "artificial intelligence",
    "cybersecurity",
    "server",
)

BUDGET_BANDS: Final[tuple[tuple[str, float | None, float | None], ...]] = (
    ("unknown", None, None),
    ("< 100k", 0.0, 100_000.0),
    ("100k - < 500k", 100_000.0, 500_000.0),
    ("500k - < 1M", 500_000.0, 1_000_000.0),
    ("1M - < 5M", 1_000_000.0, 5_000_000.0),
    ("5M - < 10M", 5_000_000.0, 10_000_000.0),
    ("10M - < 50M", 10_000_000.0, 50_000_000.0),
    (">= 50M", 50_000_000.0, None),
)

_PROCUREMENT_METHOD_PATTERNS: Final[tuple[tuple[str, str, tuple[str, ...]], ...]] = (
    (
        "e_bidding",
        "วิธีประกวดราคาอิเล็กทรอนิกส์ (e-bidding)",
        ("วิธีประกวดราคาอิเล็กทรอนิกส์", "e-bidding", "ebidding"),
    ),
    (
        "e_market",
        "วิธีตลาดอิเล็กทรอนิกส์ (e-market)",
        ("วิธีตลาดอิเล็กทรอนิกส์", "e-market", "emarket"),
    ),
    (
        "specific",
        "วิธีเฉพาะเจาะจง",
        ("วิธีเฉพาะเจาะจง",),
    ),
    (
        "selection",
        "วิธีคัดเลือก",
        ("วิธีคัดเลือก",),
    ),
    (
        "general_invitation",
        "วิธีประกาศเชิญชวนทั่วไป",
        ("วิธีประกาศเชิญชวนทั่วไป",),
    ),
    (
        "price_inquiry",
        "วิธีสอบราคา",
        ("วิธีสอบราคา",),
    ),
)

_PROJECT_NUMBER_RE = re.compile(r"(?<!\d)(\d{11})(?!\d)")
_MALFORMED_HEADER_TOKENS: Final[frozenset[str]] = frozenset(
    {"ชื่อโครงการ", "ชื่อหน่วยงาน", "เลขที่โครงการ", "หน่วยจัดซื้อ", "วงเงินงบประมาณ"}
)

_POLICY_ORDER: Final[tuple[str, ...]] = (
    "policy_a_current",
    "policy_b_it_maintenance",
    "policy_c_all_maintenance_scored",
    "policy_d_profile_specific",
)

_POLICY_DESCRIPTIONS: Final[dict[str, str]] = {
    "policy_a_current": (
        "Current exclusions: block ทางหลวง, วิธีคัดเลือก, บำรุงรักษา, วิธีเฉพาะเจาะจง."
    ),
    "policy_b_it_maintenance": (
        "Allow IT/data-related maintenance: waive บำรุงรักษา when IT/data markers match; "
        "keep ทางหลวง, วิธีคัดเลือก, วิธีเฉพาะเจาะจง blocked."
    ),
    "policy_c_all_maintenance_scored": (
        "Allow all บำรุงรักษา and flag recovered maintenance rows for downstream relevance scoring; "
        "keep ทางหลวง, วิธีคัดเลือก, วิธีเฉพาะเจาะจง blocked."
    ),
    "policy_d_profile_specific": (
        "Profile-specific configurable exclusion rules mapped to worker profiles (TOR / TOE / LUE) "
        "with explicit business categories."
    ),
}

_VALID_RELEVANCE_VALUES: Final[frozenset[str]] = frozenset({"yes", "no", "unsure"})

REVIEW_CSV_COLUMNS: Final[tuple[str, ...]] = (
    "canonical_id",
    "project_number",
    "data_origin",
    "assigned_profile",
    "keywords",
    "agency",
    "purchasing_unit",
    "project_name",
    "budget_thb",
    "procurement_method",
    "source_status_text",
    "stage_eligibility_outcome",
    "policy_a_decision",
    "policy_a_matched_rules",
    "policy_b_decision",
    "policy_c_decision",
    "policy_d_decision",
    "policy_flips",
    "review_reason",
    "business_relevant",
    "business_category",
    "reviewer_notes",
)


@dataclass(frozen=True, slots=True)
class PolicyDProfileRule:
    """Configurable Policy D exclusion settings for a single worker profile."""

    profile: str
    business_category: str
    exclusion_rules: tuple[str, ...]
    allow_it_maintenance: bool = False
    allow_all_maintenance_with_flag: bool = False
    specific_method_min_budget_thb: float | None = None
    flag_recovered_for_scoring: bool = False


DEFAULT_POLICY_D_CONFIG: Final[dict[str, PolicyDProfileRule]] = {
    "tor": PolicyDProfileRule(
        profile="tor",
        business_category="it_data_consulting",
        exclusion_rules=("ทางหลวง", "บำรุงรักษา", "วิธีเฉพาะเจาะจง"),
        allow_it_maintenance=True,
        allow_all_maintenance_with_flag=False,
        specific_method_min_budget_thb=None,
        flag_recovered_for_scoring=True,
    ),
    "toe": PolicyDProfileRule(
        profile="toe",
        business_category="av_display_hardware",
        exclusion_rules=("ทางหลวง", "บำรุงรักษา", "วิธีเฉพาะเจาะจง"),
        allow_it_maintenance=False,
        allow_all_maintenance_with_flag=False,
        specific_method_min_budget_thb=None,
        flag_recovered_for_scoring=False,
    ),
    "lue": PolicyDProfileRule(
        profile="lue",
        business_category="media_pr_web_training",
        exclusion_rules=("ทางหลวง", "บำรุงรักษา", "วิธีเฉพาะเจาะจง"),
        allow_it_maintenance=False,
        allow_all_maintenance_with_flag=False,
        specific_method_min_budget_thb=500_000.0,
        flag_recovered_for_scoring=True,
    ),
    "unassigned": PolicyDProfileRule(
        profile="unassigned",
        business_category="general_unassigned",
        exclusion_rules=DEFAULT_EXCLUSION_RULES,
        allow_it_maintenance=True,
        allow_all_maintenance_with_flag=False,
        specific_method_min_budget_thb=None,
        flag_recovered_for_scoring=False,
    ),
}


@dataclass(frozen=True, slots=True)
class WorkloadBaseline:
    """Per-project download and processing workload baseline for incremental sizing."""

    avg_top_level_files_per_project: float = 2.75
    avg_total_occurrences_per_project: float = 2.75
    avg_download_mb_per_project: float = 9.55
    sample_project_count: int = 0
    source: str = "default_colab_section_1_2_reference"


@dataclass(frozen=True, slots=True)
class RelevanceLabel:
    """Human relevance review label attached by canonical_id or project_number."""

    business_relevant: str  # "yes" | "no" | "unsure"
    business_category: str = ""
    reviewer_notes: str = ""


def _normalize_str(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_budget(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    cleaned = re.sub(r"[^\d.\-]", "", text.replace(",", ""))
    if not cleaned or cleaned in {".", "-", "-."}:
        return None
    try:
        return float(Decimal(cleaned))
    except InvalidOperation:
        return None


def _parse_year(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1900 <= value <= 2999 else None
    text = str(value).strip()
    match = re.search(r"(?:25\d{2}|20\d{2})", text)
    if match:
        return int(match.group(0))
    return None


def _extract_project_number(value: object) -> str:
    text = _normalize_str(value)
    if not text:
        return ""
    match = _PROJECT_NUMBER_RE.search(text)
    if match:
        return match.group(1)
    return ""


def _is_malformed_header_row(
    *, project_number: str, project_name: str, agency: str
) -> bool:
    pn = project_number.strip()
    name = project_name.strip()
    ag = agency.strip()
    if pn in _MALFORMED_HEADER_TOKENS or name in _MALFORMED_HEADER_TOKENS:
        return True
    if ag.startswith("วิธีการจัดชื้อจัดจ้าง") or ag.startswith("วิธีการจัดซื้อจัดจ้าง"):
        return True
    return False


def classify_budget_band(budget_thb: float | None) -> str:
    """Map a THB budget amount into a deterministic reporting band."""
    if budget_thb is None:
        return "unknown"
    val = float(budget_thb)
    for label, lower, upper in BUDGET_BANDS:
        if lower is None and upper is None:
            continue
        if lower is not None and val < lower:
            continue
        if upper is not None and val >= upper:
            continue
        return label
    return "< 100k"


def infer_procurement_method(
    *, explicit_method: str | None, project_name: str | None
) -> tuple[str, str, str]:
    """Return ``(normalized_code, display_label, source)`` for procurement method."""
    explicit = _normalize_str(explicit_method)
    if explicit:
        explicit_cf = explicit.casefold()
        for code, display, markers in _PROCUREMENT_METHOD_PATTERNS:
            if any(m.casefold() in explicit_cf for m in markers):
                return code, display, "explicit"
        return "other_explicit", explicit, "explicit"

    name = _normalize_str(project_name)
    if name:
        name_cf = name.casefold()
        for code, display, markers in _PROCUREMENT_METHOD_PATTERNS:
            if any(m.casefold() in name_cf for m in markers):
                return code, display, "inferred_from_project_name"
    return "unspecified", "unspecified", "unknown"


def _evaluate_stage_eligibility(
    source_status_text: str, *, prelim_pricing_flag: bool | None = None
) -> dict[str, Any]:
    if prelim_pricing_flag is True or is_preliminary_pricing_status(source_status_text):
        return {
            "eligible": False,
            "outcome": "ineligible_prelim_pricing",
            "is_invitation_stage": False,
            "is_discoverable_stage": False,
            "is_preliminary_pricing": True,
        }
    status = source_status_text.strip()
    if not status:
        return {
            "eligible": None,
            "outcome": "unknown",
            "is_invitation_stage": False,
            "is_discoverable_stage": False,
            "is_preliminary_pricing": False,
        }
    inv = is_invitation_stage_status(status)
    disc = is_discoverable_stage_status(status)
    if inv:
        return {
            "eligible": True,
            "outcome": "eligible_invitation",
            "is_invitation_stage": True,
            "is_discoverable_stage": True,
            "is_preliminary_pricing": False,
        }
    if disc:
        return {
            "eligible": True,
            "outcome": "eligible_pre_award",
            "is_invitation_stage": False,
            "is_discoverable_stage": True,
            "is_preliminary_pricing": False,
        }
    return {
        "eligible": False,
        "outcome": "ineligible_post_award_or_other",
        "is_invitation_stage": False,
        "is_discoverable_stage": False,
        "is_preliminary_pricing": False,
    }


def _build_keyword_to_profiles_map() -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = defaultdict(list)
    for profile_name in sorted(PROFILE_DEFAULTS.keys()):
        defaults = PROFILE_DEFAULTS[profile_name]
        for kw in defaults.keywords:
            norm_kw = kw.strip().casefold()
            if profile_name not in mapping[norm_kw]:
                mapping[norm_kw].append(profile_name)
    return dict(mapping)


_KEYWORD_TO_PROFILES: Final[dict[str, list[str]]] = _build_keyword_to_profiles_map()
_PROFILE_PRIORITY: Final[tuple[str, ...]] = ("tor", "toe", "lue")


def _resolve_profiles_for_keywords(keywords: Sequence[str]) -> tuple[list[str], str]:
    matched: set[str] = set()
    for kw in keywords:
        for prof in _KEYWORD_TO_PROFILES.get(kw.strip().casefold(), ()):
            matched.add(prof)
    ordered = [p for p in _PROFILE_PRIORITY if p in matched] + sorted(
        p for p in matched if p not in _PROFILE_PRIORITY
    )
    assigned = ordered[0] if ordered else "unassigned"
    return ordered, assigned


def _match_rules_against_fields(
    *,
    project_name: str,
    agency: str,
    procurement_method: str,
    rules: Sequence[str],
) -> tuple[list[str], list[str]]:
    # Production browser_discovery.py checks SKIP_KEYWORDS_IN_PROJECT strictly against
    # project_name (never agency), so an agency such as กรมทางหลวง posting an IT tender
    # is not falsely excluded under Policy A.
    _ = (agency, procurement_method)
    fields = {
        "project_name": project_name.casefold(),
    }
    matched_rules: set[str] = set()
    matched_fields: set[str] = set()
    for rule in rules:
        norm = rule.strip()
        if not norm:
            continue
        rule_cf = norm.casefold()
        for field_name, field_val in fields.items():
            if field_val and rule_cf in field_val:
                matched_rules.add(norm)
                matched_fields.add(field_name)
    return sorted(matched_rules), sorted(matched_fields)


def _match_it_data_markers(
    project_name: str, markers: Sequence[str] = IT_DATA_MARKERS
) -> list[str]:
    text_cf = (project_name or "").casefold()
    if not text_cf:
        return []
    hits = [m for m in markers if m.casefold() in text_cf]
    return sorted(set(hits))


def evaluate_policies_for_project(
    *,
    project_name: str,
    agency: str,
    procurement_method: str,
    budget_thb: float | None,
    keywords: Sequence[str],
    base_exclusion_rules: Sequence[str] = DEFAULT_EXCLUSION_RULES,
    it_data_markers: Sequence[str] = IT_DATA_MARKERS,
    policy_d_config: Mapping[str, PolicyDProfileRule] | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate Policies A, B, C, and D for a single canonical project."""
    active_d_cfg = policy_d_config or DEFAULT_POLICY_D_CONFIG
    matched_profiles, assigned_profile = _resolve_profiles_for_keywords(keywords)
    it_hits = _match_it_data_markers(project_name, it_data_markers)

    # Policy A: current exclusions
    a_rules, a_fields = _match_rules_against_fields(
        project_name=project_name,
        agency=agency,
        procurement_method=procurement_method,
        rules=base_exclusion_rules,
    )
    policy_a = {
        "decision": "excluded" if a_rules else "accepted",
        "excluded": bool(a_rules),
        "matched_rules": a_rules,
        "matched_fields": a_fields,
        "waived_rules": [],
        "it_data_markers_matched": it_hits,
        "flagged_for_relevance_scoring": False,
        "reason": "matched_current_exclusion_rule" if a_rules else "accepted",
    }

    # Policy B: allow IT/data-related maintenance (waive บำรุงรักษา when IT markers match)
    b_waived: list[str] = []
    b_remaining = list(a_rules)
    if "บำรุงรักษา" in b_remaining and it_hits:
        b_remaining.remove("บำรุงรักษา")
        b_waived.append("บำรุงรักษา")
    b_recovered = policy_a["excluded"] and not b_remaining
    _, b_fields = (
        _match_rules_against_fields(
            project_name=project_name,
            agency=agency,
            procurement_method=procurement_method,
            rules=b_remaining,
        )
        if b_remaining
        else ([], [])
    )
    policy_b = {
        "decision": "excluded" if b_remaining else "accepted",
        "excluded": bool(b_remaining),
        "matched_rules": sorted(b_remaining),
        "matched_fields": b_fields,
        "waived_rules": sorted(b_waived),
        "it_data_markers_matched": it_hits,
        "flagged_for_relevance_scoring": False,
        "reason": (
            "recovered_it_data_maintenance"
            if b_recovered
            else ("matched_exclusion_rule" if b_remaining else "accepted")
        ),
    }

    # Policy C: allow all บำรุงรักษา and flag for downstream relevance scoring
    c_waived: list[str] = []
    c_remaining = list(a_rules)
    if "บำรุงรักษา" in c_remaining:
        c_remaining.remove("บำรุงรักษา")
        c_waived.append("บำรุงรักษา")
    c_recovered = policy_a["excluded"] and not c_remaining
    _, c_fields = (
        _match_rules_against_fields(
            project_name=project_name,
            agency=agency,
            procurement_method=procurement_method,
            rules=c_remaining,
        )
        if c_remaining
        else ([], [])
    )
    policy_c = {
        "decision": "excluded" if c_remaining else "accepted",
        "excluded": bool(c_remaining),
        "matched_rules": sorted(c_remaining),
        "matched_fields": c_fields,
        "waived_rules": sorted(c_waived),
        "it_data_markers_matched": it_hits,
        "flagged_for_relevance_scoring": bool(c_recovered),
        "reason": (
            "recovered_maintenance_flagged_for_scoring"
            if c_recovered
            else ("matched_exclusion_rule" if c_remaining else "accepted")
        ),
    }

    # Policy D: profile-specific configurable exclusion rules (accept if any matched profile accepts)
    profiles_to_check = matched_profiles or ["unassigned"]
    profile_evals: list[dict[str, Any]] = []
    for prof_name in profiles_to_check:
        rule_cfg = active_d_cfg.get(prof_name) or active_d_cfg.get("unassigned")
        if rule_cfg is None:
            rule_cfg = DEFAULT_POLICY_D_CONFIG["unassigned"]
        d_rules, d_fields = _match_rules_against_fields(
            project_name=project_name,
            agency=agency,
            procurement_method=procurement_method,
            rules=rule_cfg.exclusion_rules,
        )
        d_waived: list[str] = []
        d_remaining = list(d_rules)

        # Record rules present in Policy A that this profile intentionally omits (e.g. วิธีคัดเลือก)
        for base_r in a_rules:
            if base_r not in rule_cfg.exclusion_rules and base_r not in d_waived:
                d_waived.append(base_r)

        if "บำรุงรักษา" in d_remaining:
            if rule_cfg.allow_all_maintenance_with_flag:
                d_remaining.remove("บำรุงรักษา")
                d_waived.append("บำรุงรักษา")
            elif rule_cfg.allow_it_maintenance and it_hits:
                d_remaining.remove("บำรุงรักษา")
                d_waived.append("บำรุงรักษา")

        if (
            "วิธีเฉพาะเจาะจง" in d_remaining
            and rule_cfg.specific_method_min_budget_thb is not None
            and budget_thb is not None
            and float(budget_thb) >= float(rule_cfg.specific_method_min_budget_thb)
        ):
            d_remaining.remove("วิธีเฉพาะเจาะจง")
            d_waived.append("วิธีเฉพาะเจาะจง")

        d_excluded = bool(d_remaining)
        _, d_remaining_fields = (
            _match_rules_against_fields(
                project_name=project_name,
                agency=agency,
                procurement_method=procurement_method,
                rules=d_remaining,
            )
            if d_excluded
            else ([], [])
        )
        d_recovered = policy_a["excluded"] and not d_excluded
        profile_evals.append(
            {
                "profile": rule_cfg.profile,
                "business_category": rule_cfg.business_category,
                "excluded": d_excluded,
                "matched_rules": sorted(d_remaining),
                "matched_fields": d_remaining_fields,
                "waived_rules": sorted(set(d_waived)),
                "flagged_for_relevance_scoring": bool(
                    d_recovered
                    and (
                        rule_cfg.flag_recovered_for_scoring
                        or rule_cfg.allow_all_maintenance_with_flag
                    )
                ),
            }
        )

    # Choose first accepting profile evaluation if any; otherwise primary assigned profile evaluation
    chosen_d = next(
        (ev for ev in profile_evals if not ev["excluded"]), profile_evals[0]
    )
    d_recovered = policy_a["excluded"] and not chosen_d["excluded"]
    policy_d = {
        "decision": "excluded" if chosen_d["excluded"] else "accepted",
        "excluded": chosen_d["excluded"],
        "profile_applied": chosen_d["profile"],
        "business_category": chosen_d["business_category"],
        "matched_profiles": matched_profiles,
        "assigned_profile": assigned_profile,
        "matched_rules": chosen_d["matched_rules"],
        "matched_fields": chosen_d["matched_fields"],
        "waived_rules": chosen_d["waived_rules"],
        "it_data_markers_matched": it_hits,
        "flagged_for_relevance_scoring": chosen_d["flagged_for_relevance_scoring"],
        "reason": (
            f"recovered_by_profile_{chosen_d['profile']}"
            if d_recovered
            else (
                "matched_profile_exclusion_rule" if chosen_d["excluded"] else "accepted"
            )
        ),
    }

    return {
        "policy_a_current": policy_a,
        "policy_b_it_maintenance": policy_b,
        "policy_c_all_maintenance_scored": policy_c,
        "policy_d_profile_specific": policy_d,
    }


@dataclass
class _PopulationProject:
    project_number: str = ""
    project_name: str = ""
    search_name: str = ""
    agency: str = ""
    purchasing_unit: str = ""
    procurement_method_explicit: str = ""
    budget_thb: float | None = None
    proposal_submission_date: str = ""
    declared_site_year: int | None = None
    source_status_text: str = ""
    tracking_status: str = ""
    reported_prelim_pricing: bool | None = None
    top_level_artifact_count: int = 0
    total_artifact_occurrence_count: int = 0
    keywords: set[str] = field(default_factory=set)
    source_origins: set[str] = field(default_factory=set)
    source_inputs: set[str] = field(default_factory=set)
    known_failure_tags: set[str] = field(default_factory=set)
    observed_pages: set[int] = field(default_factory=set)

    @property
    def data_origin(self) -> str:
        if not self.source_origins:
            return DATA_ORIGIN_DOWNLOADS_ONLY
        return max(
            self.source_origins,
            key=lambda o: _DATA_ORIGIN_PRECEDENCE.get(o, 0),
        )

    def canonical_id(self) -> str:
        return generate_canonical_id(
            project_number=self.project_number,
            organization_name=self.agency,
            project_name=self.project_name or self.search_name,
            proposal_submission_date=self.proposal_submission_date,
            budget_amount=self.budget_thb,
        )

    def canonical_fingerprint(self) -> str:
        return generate_canonical_fingerprint(
            organization_name=self.agency,
            project_name=self.project_name or self.search_name,
            proposal_submission_date=self.proposal_submission_date,
            budget_amount=self.budget_thb,
        )

    def merge_from(self, other: "_PopulationProject") -> None:
        if other.project_number and not self.project_number:
            self.project_number = other.project_number
        # Prefer richer/non-downloads-only project_name (e.g. pre-filter search row over folder name)
        if other.project_name and (
            not self.project_name
            or (
                self.data_origin == DATA_ORIGIN_DOWNLOADS_ONLY
                and other.data_origin != DATA_ORIGIN_DOWNLOADS_ONLY
            )
            or len(other.project_name) > len(self.project_name)
        ):
            self.project_name = other.project_name
        if other.search_name and not self.search_name:
            self.search_name = other.search_name
        if other.agency and not self.agency:
            self.agency = other.agency
        if other.purchasing_unit and not self.purchasing_unit:
            self.purchasing_unit = other.purchasing_unit
        if other.procurement_method_explicit and not self.procurement_method_explicit:
            self.procurement_method_explicit = other.procurement_method_explicit
        if other.budget_thb is not None and self.budget_thb is None:
            self.budget_thb = other.budget_thb
        if other.proposal_submission_date and not self.proposal_submission_date:
            self.proposal_submission_date = other.proposal_submission_date
        if other.declared_site_year is not None and self.declared_site_year is None:
            self.declared_site_year = other.declared_site_year
        # Prefer non-empty source_status_text (and prefer pre-filter status over empty)
        if other.source_status_text and (
            not self.source_status_text
            or (
                DATA_ORIGIN_PRE_FILTER in other.source_origins
                and DATA_ORIGIN_PRE_FILTER not in self.source_origins
            )
        ):
            self.source_status_text = other.source_status_text
        if other.tracking_status and not self.tracking_status:
            self.tracking_status = other.tracking_status
        if (
            other.reported_prelim_pricing is not None
            and self.reported_prelim_pricing is None
        ):
            self.reported_prelim_pricing = other.reported_prelim_pricing
        self.top_level_artifact_count = max(
            self.top_level_artifact_count, other.top_level_artifact_count
        )
        self.total_artifact_occurrence_count = max(
            self.total_artifact_occurrence_count, other.total_artifact_occurrence_count
        )
        self.keywords.update(other.keywords)
        self.source_origins.update(other.source_origins)
        self.source_inputs.update(other.source_inputs)
        self.known_failure_tags.update(other.known_failure_tags)
        self.observed_pages.update(other.observed_pages)


def _merge_project(
    projects_by_cid: dict[str, _PopulationProject], candidate: _PopulationProject
) -> str:
    cid = candidate.canonical_id()
    if cid not in projects_by_cid:
        projects_by_cid[cid] = candidate
    else:
        projects_by_cid[cid].merge_from(candidate)
    return cid


def parse_search_rows_snapshot(
    snapshot: Mapping[str, Any],
    *,
    stats: SanitizationStats | None = None,
    extra_home_prefixes: Sequence[str] = (),
) -> tuple[list[_PopulationProject], dict[str, Any]]:
    """Parse raw 7-column pre-filter ``search_rows_*.json`` snapshots accurately.

    Recovers real columns from ``cells[1..5]`` = ``[agency, purchasing_unit,
    project_name, budget, status]`` rather than the legacy shifted
    ``status_cell_idx4`` / ``project_name`` fields.
    """
    active_stats = stats if stats is not None else SanitizationStats()

    # Sanitize top-level metadata (e.g. profile_dir) so redactions are counted and never leak
    top_meta = {k: v for k, v in snapshot.items() if k != "pages"}
    clean_meta = sanitize_value(
        top_meta, active_stats, extra_home_prefixes=extra_home_prefixes
    )

    default_keyword = _normalize_str(
        clean_meta.get("keyword") or clean_meta.get("search_keyword")
    )
    default_year = _parse_year(
        clean_meta.get("declared_site_year")
        or clean_meta.get("site_year")
        or clean_meta.get("year")
    )

    pages = snapshot.get("pages")
    if not isinstance(pages, list):
        # Support flat {"rows": [...]} fallback
        raw_rows = snapshot.get("rows")
        pages = (
            [{"page_num": 1, "rows": raw_rows}] if isinstance(raw_rows, list) else []
        )

    parsed_projects: list[_PopulationProject] = []
    raw_row_count = 0
    malformed_rows_skipped = 0
    shifted_legacy_rows_corrected = 0
    egp_results_found_reported: int | None = None

    for page_obj in pages:
        if not isinstance(page_obj, Mapping):
            continue
        page_num = page_obj.get("page_num")
        found_str = _normalize_str(page_obj.get("egp_results_found_count"))
        if found_str and egp_results_found_reported is None:
            digits = re.sub(r"[^\d]", "", found_str)
            if digits:
                egp_results_found_reported = int(digits)

        # Detect header layout if all_tables is available
        headers: list[str] = []
        all_tables = page_obj.get("all_tables")
        if isinstance(all_tables, list):
            for tbl in all_tables:
                if isinstance(tbl, Mapping) and tbl.get("matches_results_headers"):
                    raw_ths = tbl.get("header_ths")
                    if isinstance(raw_ths, list):
                        headers = [_normalize_str(h) for h in raw_ths]
                    break

        rows = page_obj.get("rows")
        if not isinstance(rows, list):
            continue
        for raw_row in rows:
            if not isinstance(raw_row, Mapping):
                continue
            raw_row_count += 1
            clean_row = sanitize_value(
                raw_row, active_stats, extra_home_prefixes=extra_home_prefixes
            )
            cells = clean_row.get("cells")
            if isinstance(cells, list) and len(cells) >= 6:
                # 7-column standard e-GP layout:
                # [0]=ลำดับ, [1]=หน่วยงาน, [2]=หน่วยจัดซื้อ, [3]=ชื่อโครงการ,
                # [4]=วงเงินงบประมาณ (บาท), [5]=สถานะโครงการ, [6]=ดูข้อมูล
                has_purchasing_unit = len(cells) >= 7 or (
                    len(headers) >= 6 and "หน่วยจัดซื้อ" in headers[2]
                )
                if has_purchasing_unit:
                    agency = _normalize_str(cells[1])
                    purchasing_unit = _normalize_str(cells[2])
                    project_name = _normalize_str(cells[3])
                    budget_raw = cells[4]
                    status_text = _normalize_str(cells[5])
                    if (
                        clean_row.get("status_cell_idx4") == cells[4]
                        and _normalize_str(clean_row.get("project_name"))
                        == purchasing_unit
                    ):
                        shifted_legacy_rows_corrected += 1
                else:
                    # 6-column layout without separate purchasing_unit
                    agency = _normalize_str(cells[1])
                    purchasing_unit = ""
                    project_name = _normalize_str(cells[2])
                    budget_raw = cells[3]
                    status_text = _normalize_str(cells[4])
            else:
                # Non-cell fallback
                agency = _normalize_str(
                    clean_row.get("agency") or clean_row.get("organization")
                )
                purchasing_unit = _normalize_str(clean_row.get("purchasing_unit"))
                project_name = _normalize_str(clean_row.get("project_name"))
                budget_raw = (
                    clean_row.get("budget_thb")
                    or clean_row.get("budget")
                    or clean_row.get("budget_amount")
                )
                status_text = _normalize_str(
                    clean_row.get("source_status_text") or clean_row.get("status")
                )

            pn = _extract_project_number(
                clean_row.get("project_number") or clean_row.get("project_id")
            ) or _extract_project_number(project_name)
            has_no_results_cell = isinstance(cells, list) and any(
                "ไม่พบข้อมูล" in _normalize_str(c) for c in cells
            )
            if (
                has_no_results_cell
                or "ไม่พบข้อมูล" in project_name
                or "ไม่พบข้อมูล" in agency
                or _is_malformed_header_row(
                    project_number=pn, project_name=project_name, agency=agency
                )
                or (not project_name and not pn)
            ):
                malformed_rows_skipped += 1
                continue
            budget_thb = _parse_budget(budget_raw)
            row_kw = (
                _normalize_str(
                    clean_row.get("keyword") or clean_row.get("search_keyword")
                )
                or default_keyword
            )
            row_year = (
                _parse_year(
                    clean_row.get("declared_site_year") or clean_row.get("year")
                )
                or default_year
            )

            proj = _PopulationProject(
                project_number=pn,
                project_name=project_name,
                agency=agency,
                purchasing_unit=purchasing_unit,
                procurement_method_explicit=_normalize_str(
                    clean_row.get("procurement_method")
                ),
                budget_thb=budget_thb,
                declared_site_year=row_year,
                source_status_text=status_text,
                keywords={row_kw} if row_kw else set(),
                source_origins={DATA_ORIGIN_PRE_FILTER},
                source_inputs={"search_rows_snapshot"},
                observed_pages={int(page_num)} if isinstance(page_num, int) else set(),
            )
            parsed_projects.append(proj)

    meta_summary = {
        "keyword": default_keyword or None,
        "declared_site_year": default_year,
        "pages_scanned": len(pages),
        "raw_rows_scanned": raw_row_count,
        "malformed_rows_skipped": malformed_rows_skipped,
        "shifted_legacy_rows_corrected": shifted_legacy_rows_corrected,
        "egp_results_found_reported": egp_results_found_reported,
    }
    return parsed_projects, meta_summary


def _load_di01_bundle(
    bundle_path: Path,
    *,
    projects_by_cid: dict[str, _PopulationProject],
    stats: SanitizationStats,
    extra_home_prefixes: Sequence[str],
    top_level_bytes_by_cid: dict[str, int],
    malformed_rows_skipped: list[str],
) -> dict[str, int]:
    loaded_projects = 0
    loaded_occurrences = 0
    raw_bytes_by_orig_cid: dict[str, int] = {}
    orig_cid_to_merged_cid: dict[str, str] = {}
    with bundle_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if not isinstance(rec, Mapping):
                continue
            rec_type = rec.get("record_type")
            if rec_type == "artifact_occurrence":
                loaded_occurrences += 1
                if int(rec.get("nesting_depth") or 0) == 0:
                    cid = _normalize_str(rec.get("canonical_id"))
                    size = int(rec.get("size_bytes") or 0)
                    if cid and size > 0:
                        raw_bytes_by_orig_cid[cid] = (
                            raw_bytes_by_orig_cid.get(cid, 0) + size
                        )
                continue
            if rec_type != "project":
                continue

            clean = sanitize_value(rec, stats, extra_home_prefixes=extra_home_prefixes)
            orig_cid = _normalize_str(clean.get("canonical_id"))
            raw_pn = _normalize_str(clean.get("project_number"))
            name = _normalize_str(clean.get("project_name"))
            agency = _normalize_str(clean.get("agency"))

            if _is_malformed_header_row(
                project_number=raw_pn, project_name=name, agency=agency
            ):
                malformed_rows_skipped.append(
                    _normalize_str(clean.get("canonical_id")) or f"malformed:{raw_pn}"
                )
                continue

            pn = _extract_project_number(raw_pn) or raw_pn
            src_inputs = set(
                _normalize_str(s)
                for s in (clean.get("source_inputs") or [])
                if _normalize_str(s)
            )
            if "crawl_report" in src_inputs:
                origin = DATA_ORIGIN_PRE_FILTER
            elif (
                "procurement_index_xlsx" in src_inputs
                or "crawler_manifest" in src_inputs
                or bool(clean.get("keywords"))
                or bool(agency)
                or clean.get("budget_thb") is not None
            ):
                origin = DATA_ORIGIN_POST_FILTER
            else:
                origin = DATA_ORIGIN_DOWNLOADS_ONLY

            kws: set[str] = set()
            if clean.get("keyword"):
                kws.add(_normalize_str(clean["keyword"]))
            for kw in clean.get("keywords") or []:
                norm_kw = _normalize_str(kw)
                if norm_kw:
                    kws.add(norm_kw)

            stage_elig = clean.get("stage_eligibility") or {}
            prelim_flag = (
                True
                if isinstance(stage_elig, Mapping)
                and stage_elig.get("is_preliminary_pricing") is True
                else None
            )

            proj = _PopulationProject(
                project_number=pn,
                project_name=name,
                agency=agency,
                procurement_method_explicit=_normalize_str(
                    clean.get("procurement_method")
                ),
                budget_thb=_parse_budget(clean.get("budget_thb")),
                proposal_submission_date=_normalize_str(
                    clean.get("proposal_submission_date")
                ),
                declared_site_year=_parse_year(clean.get("declared_site_year")),
                source_status_text=_normalize_str(clean.get("source_status_text")),
                tracking_status=_normalize_str(clean.get("tracking_status")),
                reported_prelim_pricing=prelim_flag,
                top_level_artifact_count=int(
                    clean.get("top_level_artifact_count") or 0
                ),
                total_artifact_occurrence_count=int(
                    clean.get("total_artifact_occurrence_count") or 0
                ),
                keywords=kws,
                source_origins={origin},
                source_inputs=src_inputs or {"di01_bundle"},
                known_failure_tags=set(
                    _normalize_str(t)
                    for t in (clean.get("known_failure_tags") or [])
                    if _normalize_str(t)
                ),
            )
            merged_cid = _merge_project(projects_by_cid, proj)
            if orig_cid:
                orig_cid_to_merged_cid[orig_cid] = merged_cid
            loaded_projects += 1

    for orig_cid, size in raw_bytes_by_orig_cid.items():
        target_cid = orig_cid_to_merged_cid.get(orig_cid, orig_cid)
        top_level_bytes_by_cid[target_cid] = (
            top_level_bytes_by_cid.get(target_cid, 0) + size
        )

    return {
        "di01_projects_loaded": loaded_projects,
        "di01_occurrences_scanned": loaded_occurrences,
    }


def _load_crawl_report_pre_filter(
    report_path: Path,
    *,
    projects_by_cid: dict[str, _PopulationProject],
    stats: SanitizationStats,
    extra_home_prefixes: Sequence[str],
    malformed_rows_skipped: list[str],
) -> int:
    raw_text = report_path.read_text(encoding="utf-8")
    rows: list[Mapping[str, Any]] = []
    default_keyword = ""
    default_year: int | None = None

    stripped = raw_text.lstrip()
    if report_path.suffix.casefold() == ".jsonl":
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, Mapping):
                rows.append(obj)
    elif stripped.startswith("["):
        parsed = json.loads(raw_text)
        if isinstance(parsed, list):
            rows.extend(item for item in parsed if isinstance(item, Mapping))
    else:
        parsed = json.loads(raw_text)
        if isinstance(parsed, Mapping):
            list_keys = (
                "projects",
                "rows",
                "items",
                "records",
                "results",
                "candidates",
                "accepted_projects",
                "excluded_projects",
            )
            top_meta = {k: v for k, v in parsed.items() if k not in list_keys}
            clean_top = sanitize_value(
                top_meta, stats, extra_home_prefixes=extra_home_prefixes
            )
            default_keyword = _normalize_str(
                clean_top.get("keyword") or clean_top.get("search_keyword")
            )
            default_year = _parse_year(
                clean_top.get("declared_site_year")
                or clean_top.get("site_year")
                or clean_top.get("year")
            )
            found_any = False
            for key in list_keys:
                val = parsed.get(key)
                if isinstance(val, list):
                    found_any = True
                    rows.extend(item for item in val if isinstance(item, Mapping))
            if not found_any and (
                parsed.get("project_number") or parsed.get("project_name")
            ):
                rows.append(parsed)

    loaded = 0
    for raw_row in rows:
        clean = sanitize_value(raw_row, stats, extra_home_prefixes=extra_home_prefixes)
        raw_pn = _normalize_str(
            clean.get("project_number")
            or clean.get("project_id")
            or clean.get("project_no")
            or clean.get("เลขที่โครงการ")
        )
        name = _normalize_str(
            clean.get("project_name")
            or clean.get("title")
            or clean.get("name")
            or clean.get("ชื่อโครงการ")
        )
        agency = _normalize_str(
            clean.get("agency")
            or clean.get("organization")
            or clean.get("organization_name")
            or clean.get("หน่วยงาน")
        )
        if _is_malformed_header_row(
            project_number=raw_pn, project_name=name, agency=agency
        ):
            malformed_rows_skipped.append(f"crawl_report_malformed:{raw_pn}")
            continue
        pn = _extract_project_number(raw_pn) or _extract_project_number(name) or raw_pn
        kws: set[str] = set()
        for k_field in ("keyword", "search_keyword", "คำค้นหา"):
            kv = _normalize_str(clean.get(k_field))
            if kv:
                kws.add(kv)
        if isinstance(clean.get("keywords"), list):
            for kv in clean["keywords"]:
                norm_kv = _normalize_str(kv)
                if norm_kv:
                    kws.add(norm_kv)
        if not kws and default_keyword:
            kws.add(default_keyword)

        proj = _PopulationProject(
            project_number=pn,
            project_name=name,
            search_name=_normalize_str(clean.get("search_name")),
            agency=agency,
            purchasing_unit=_normalize_str(
                clean.get("purchasing_unit") or clean.get("หน่วยจัดซื้อ")
            ),
            procurement_method_explicit=_normalize_str(
                clean.get("procurement_method")
                or clean.get("method")
                or clean.get("วิธีจัดหา")
            ),
            budget_thb=_parse_budget(
                clean.get("budget_thb")
                or clean.get("budget")
                or clean.get("budget_amount")
                or clean.get("วงเงินงบประมาณ")
            ),
            proposal_submission_date=_normalize_str(
                clean.get("proposal_submission_date") or clean.get("submission_date")
            ),
            declared_site_year=_parse_year(
                clean.get("declared_site_year")
                or clean.get("site_year")
                or clean.get("year")
            )
            or default_year,
            source_status_text=_normalize_str(
                clean.get("source_status_text")
                or clean.get("project_status")
                or clean.get("status")
                or clean.get("สถานะโครงการ")
            ),
            tracking_status=_normalize_str(
                clean.get("tracking_status") or clean.get("project_state")
            ),
            keywords=kws,
            source_origins={DATA_ORIGIN_PRE_FILTER},
            source_inputs={"crawl_report"},
        )
        _merge_project(projects_by_cid, proj)
        loaded += 1
    return loaded


def _load_relevance_csv(
    csv_path: Path,
    *,
    stats: SanitizationStats,
    extra_home_prefixes: Sequence[str],
) -> tuple[dict[str, RelevanceLabel], dict[str, RelevanceLabel]]:
    """Load optional human relevance review CSV indexed by canonical_id and project_number."""
    by_cid: dict[str, RelevanceLabel] = {}
    by_pn: dict[str, RelevanceLabel] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw_row in reader:
            clean = sanitize_value(
                raw_row, stats, extra_home_prefixes=extra_home_prefixes
            )
            raw_rel = _normalize_str(clean.get("business_relevant")).casefold()
            if not raw_rel:
                continue
            if raw_rel not in _VALID_RELEVANCE_VALUES:
                raise ValueError(
                    f"Invalid business_relevant value {raw_rel!r}; expected one of: yes, no, unsure"
                )
            label = RelevanceLabel(
                business_relevant=raw_rel,
                business_category=_normalize_str(clean.get("business_category")),
                reviewer_notes=_normalize_str(clean.get("reviewer_notes")),
            )
            cid = _normalize_str(clean.get("canonical_id"))
            pn = _extract_project_number(clean.get("project_number")) or _normalize_str(
                clean.get("project_number")
            )
            if cid:
                by_cid[cid] = label
            if pn:
                by_pn[pn] = label
    return by_cid, by_pn


def _compute_workload_baseline(
    population: Sequence[Mapping[str, Any]],
    top_level_bytes_by_cid: Mapping[str, int],
) -> WorkloadBaseline:
    downloaded = [
        p for p in population if int(p.get("top_level_artifact_count") or 0) > 0
    ]
    if not downloaded:
        return WorkloadBaseline()
    n = len(downloaded)
    avg_top = round(sum(int(p["top_level_artifact_count"]) for p in downloaded) / n, 2)
    avg_total = round(
        sum(int(p["total_artifact_occurrence_count"]) for p in downloaded) / n, 2
    )
    bytes_samples = [
        top_level_bytes_by_cid[p["canonical_id"]]
        for p in downloaded
        if p["canonical_id"] in top_level_bytes_by_cid
    ]
    if bytes_samples:
        avg_mb = round((sum(bytes_samples) / len(bytes_samples)) / (1024 * 1024), 2)
    else:
        avg_mb = WorkloadBaseline().avg_download_mb_per_project
    return WorkloadBaseline(
        avg_top_level_files_per_project=avg_top,
        avg_total_occurrences_per_project=avg_total,
        avg_download_mb_per_project=avg_mb,
        sample_project_count=n,
        source="di01_empirical_downloaded_projects",
    )


def _summarize_stratum_policies(
    projects: Sequence[Mapping[str, Any]],
    *,
    workload_baseline: WorkloadBaseline,
    has_relevance_labels: bool,
) -> dict[str, Any]:
    total = len(projects)
    total_budget = round(
        sum(float(p["budget_thb"]) for p in projects if p["budget_thb"] is not None), 2
    )
    budget_known_count = sum(1 for p in projects if p["budget_thb"] is not None)

    policy_a_excluded_ids = {
        p["canonical_id"]
        for p in projects
        if p["policies"]["policy_a_current"]["excluded"]
    }

    policies_summary: dict[str, Any] = {}
    for policy_key in _POLICY_ORDER:
        accepted = [p for p in projects if not p["policies"][policy_key]["excluded"]]
        excluded = [p for p in projects if p["policies"][policy_key]["excluded"]]
        recovered = [p for p in accepted if p["canonical_id"] in policy_a_excluded_ids]
        flagged = [
            p
            for p in accepted
            if p["policies"][policy_key].get("flagged_for_relevance_scoring")
        ]

        accepted_budget = round(
            sum(
                float(p["budget_thb"]) for p in accepted if p["budget_thb"] is not None
            ),
            2,
        )
        excluded_budget = round(
            sum(
                float(p["budget_thb"]) for p in excluded if p["budget_thb"] is not None
            ),
            2,
        )
        recovered_budget = round(
            sum(
                float(p["budget_thb"]) for p in recovered if p["budget_thb"] is not None
            ),
            2,
        )

        rec_count = len(recovered)
        workload = {
            "incremental_projects": rec_count,
            "estimated_incremental_top_level_files": round(
                rec_count * workload_baseline.avg_top_level_files_per_project, 2
            ),
            "estimated_incremental_total_occurrences": round(
                rec_count * workload_baseline.avg_total_occurrences_per_project, 2
            ),
            "estimated_incremental_download_mb": round(
                rec_count * workload_baseline.avg_download_mb_per_project, 2
            ),
            "estimated_incremental_processing_jobs": rec_count,
            "flagged_for_relevance_scoring_jobs": len(flagged),
        }

        rule_counts: Counter[str] = Counter()
        rule_budgets: dict[str, float] = defaultdict(float)
        for p in excluded:
            for r in p["policies"][policy_key]["matched_rules"]:
                rule_counts[r] += 1
                if p["budget_thb"] is not None:
                    rule_budgets[r] += float(p["budget_thb"])

        entry: dict[str, Any] = {
            "description": _POLICY_DESCRIPTIONS[policy_key],
            "accepted_projects": len(accepted),
            "excluded_projects": len(excluded),
            "acceptance_rate": round(len(accepted) / total, 4) if total > 0 else 0.0,
            "exclusion_rate": round(len(excluded) / total, 4) if total > 0 else 0.0,
            "recovered_projects": rec_count,
            "recovered_canonical_ids": sorted(p["canonical_id"] for p in recovered),
            "accepted_budget_thb": accepted_budget,
            "excluded_budget_thb": excluded_budget,
            "recovered_budget_thb": recovered_budget,
            "flagged_for_relevance_scoring_count": len(flagged),
            "estimated_incremental_workload": workload,
            "excluded_by_rule": {
                r: {
                    "project_count": int(cnt),
                    "budget_thb": round(rule_budgets.get(r, 0.0), 2),
                }
                for r, cnt in sorted(rule_counts.items())
            },
        }

        if has_relevance_labels:
            tp = sum(
                1
                for p in accepted
                if (p.get("human_review") or {}).get("business_relevant") == "yes"
            )
            fp = sum(
                1
                for p in accepted
                if (p.get("human_review") or {}).get("business_relevant") == "no"
            )
            fn = sum(
                1
                for p in excluded
                if (p.get("human_review") or {}).get("business_relevant") == "yes"
            )
            tn = sum(
                1
                for p in excluded
                if (p.get("human_review") or {}).get("business_relevant") == "no"
            )
            unsure_total = sum(
                1
                for p in projects
                if (p.get("human_review") or {}).get("business_relevant") == "unsure"
            )
            rec_rel = [
                p
                for p in recovered
                if (p.get("human_review") or {}).get("business_relevant") == "yes"
            ]
            rec_irrel = [
                p
                for p in recovered
                if (p.get("human_review") or {}).get("business_relevant") == "no"
            ]
            rec_unsure_or_unlabeled = [
                p
                for p in recovered
                if (p.get("human_review") or {}).get("business_relevant")
                not in {"yes", "no"}
            ]
            fnr = round(fn / (tp + fn), 4) if (tp + fn) > 0 else None
            precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
            entry["relevance_metrics"] = {
                "reviewed_binary_projects": tp + fp + fn + tn,
                "reviewed_relevant_total": tp + fn,
                "reviewed_irrelevant_total": fp + tn,
                "reviewed_unsure_total": unsure_total,
                "accepted_relevant_tp": tp,
                "excluded_relevant_fn": fn,
                "accepted_irrelevant_fp": fp,
                "excluded_irrelevant_tn": tn,
                "false_negative_rate": fnr,
                "precision_among_reviewed": precision,
                "recovered_relevant_projects": len(rec_rel),
                "recovered_relevant_budget_thb": round(
                    sum(
                        float(p["budget_thb"])
                        for p in rec_rel
                        if p["budget_thb"] is not None
                    ),
                    2,
                ),
                "irrelevant_review_burden_added": len(rec_irrel),
                "unlabeled_or_unsure_recovered_projects": len(rec_unsure_or_unlabeled),
            }

        policies_summary[policy_key] = entry

    return {
        "total_projects": total,
        "projects_with_budget": budget_known_count,
        "total_budget_thb": total_budget,
        "policies": policies_summary,
    }


def _is_combined_evaluable(project: Mapping[str, Any]) -> bool:
    """Single canonical evaluable predicate shared across strata and breakdowns."""
    origin = project["data_origin"]
    eligible = project["stage_eligibility"]["eligible"]
    return (origin == DATA_ORIGIN_PRE_FILTER and eligible is True) or (
        origin == DATA_ORIGIN_POST_FILTER and eligible is not False
    )


def _compute_keyword_effectiveness(
    projects: Sequence[Mapping[str, Any]], *, has_relevance_labels: bool
) -> list[dict[str, Any]]:
    by_kw: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for p in projects:
        kws = p.get("keywords") or []
        if not kws:
            by_kw["(unassigned)"].append(p)
        else:
            for kw in kws:
                by_kw[kw].append(p)

    rows: list[dict[str, Any]] = []
    for kw in sorted(by_kw.keys()):
        group = by_kw[kw]
        origin_counts = Counter(p["data_origin"] for p in group)
        stage_elig = [p for p in group if p["stage_eligibility"]["eligible"] is True]
        evaluable = [p for p in group if _is_combined_evaluable(p)]
        pol_a_acc = [
            p for p in evaluable if not p["policies"]["policy_a_current"]["excluded"]
        ]
        pol_a_exc = [
            p for p in evaluable if p["policies"]["policy_a_current"]["excluded"]
        ]
        pol_b_acc = [
            p
            for p in evaluable
            if not p["policies"]["policy_b_it_maintenance"]["excluded"]
        ]
        pol_c_acc = [
            p
            for p in evaluable
            if not p["policies"]["policy_c_all_maintenance_scored"]["excluded"]
        ]
        pol_d_acc = [
            p
            for p in evaluable
            if not p["policies"]["policy_d_profile_specific"]["excluded"]
        ]
        row: dict[str, Any] = {
            "keyword": kw,
            "profiles": _resolve_profiles_for_keywords([kw])[0]
            if kw != "(unassigned)"
            else [],
            "unique_projects": len(group),
            "pre_filter_projects": origin_counts.get(DATA_ORIGIN_PRE_FILTER, 0),
            "post_filter_projects": origin_counts.get(DATA_ORIGIN_POST_FILTER, 0),
            "downloads_only_projects": origin_counts.get(DATA_ORIGIN_DOWNLOADS_ONLY, 0),
            "stage_eligible_projects": len(stage_elig),
            "evaluable_projects": len(evaluable),
            "policy_a_accepted": len(pol_a_acc),
            "policy_a_excluded": len(pol_a_exc),
            "policy_b_accepted": len(pol_b_acc),
            "policy_c_accepted": len(pol_c_acc),
            "policy_d_accepted": len(pol_d_acc),
            "policy_a_accepted_budget_thb": round(
                sum(
                    float(p["budget_thb"])
                    for p in pol_a_acc
                    if p["budget_thb"] is not None
                ),
                2,
            ),
            "policy_a_excluded_budget_thb": round(
                sum(
                    float(p["budget_thb"])
                    for p in pol_a_exc
                    if p["budget_thb"] is not None
                ),
                2,
            ),
        }
        if has_relevance_labels:
            rel_yes = sum(
                1
                for p in evaluable
                if (p.get("human_review") or {}).get("business_relevant") == "yes"
            )
            rel_no = sum(
                1
                for p in evaluable
                if (p.get("human_review") or {}).get("business_relevant") == "no"
            )
            row["reviewed_relevant_projects"] = rel_yes
            row["reviewed_irrelevant_projects"] = rel_no
            row["reviewed_relevance_rate"] = (
                round(rel_yes / (rel_yes + rel_no), 4)
                if (rel_yes + rel_no) > 0
                else None
            )
        rows.append(row)

    rows.sort(key=lambda r: (-int(r["unique_projects"]), str(r["keyword"])))
    return rows


def _compute_keyword_overlap_matrix(
    projects: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    all_kws = sorted({kw for p in projects for kw in (p.get("keywords") or [])})
    matrix: dict[str, dict[str, int]] = {
        k1: {k2: 0 for k2 in all_kws} for k1 in all_kws
    }
    pair_counts: Counter[tuple[str, str]] = Counter()
    multi_kw_projects = 0

    for p in projects:
        kws = sorted(set(p.get("keywords") or []))
        if len(kws) > 1:
            multi_kw_projects += 1
        for k1 in kws:
            for k2 in kws:
                matrix[k1][k2] += 1
        for idx_i in range(len(kws)):
            for idx_j in range(idx_i + 1, len(kws)):
                pair_counts[(kws[idx_i], kws[idx_j])] += 1

    overlapping_pairs = [
        {
            "keyword_a": k1,
            "keyword_b": k2,
            "shared_projects": int(cnt),
        }
        for (k1, k2), cnt in sorted(
            pair_counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1])
        )
    ]
    return {
        "keywords": all_kws,
        "multi_keyword_project_count": multi_kw_projects,
        "overlapping_pairs": overlapping_pairs,
        "matrix": matrix,
    }


def _compute_agency_distribution(
    projects: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_agency: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for p in projects:
        if p["data_origin"] == DATA_ORIGIN_DOWNLOADS_ONLY and not p.get("agency"):
            continue
        ag = p.get("agency") or "(unspecified)"
        by_agency[ag].append(p)

    rows: list[dict[str, Any]] = []
    for ag, group in by_agency.items():
        evaluable = [p for p in group if _is_combined_evaluable(p)]
        pol_a_acc = [
            p for p in evaluable if not p["policies"]["policy_a_current"]["excluded"]
        ]
        pol_a_exc = [
            p for p in evaluable if p["policies"]["policy_a_current"]["excluded"]
        ]
        pol_d_acc = [
            p
            for p in evaluable
            if not p["policies"]["policy_d_profile_specific"]["excluded"]
        ]
        rows.append(
            {
                "agency": ag,
                "unique_projects": len(group),
                "stage_eligible_projects": sum(
                    1 for p in group if p["stage_eligibility"]["eligible"] is True
                ),
                "evaluable_projects": len(evaluable),
                "policy_a_accepted": len(pol_a_acc),
                "policy_a_excluded": len(pol_a_exc),
                "policy_d_accepted": len(pol_d_acc),
                "total_budget_thb": round(
                    sum(
                        float(p["budget_thb"])
                        for p in group
                        if p["budget_thb"] is not None
                    ),
                    2,
                ),
                "policy_a_excluded_budget_thb": round(
                    sum(
                        float(p["budget_thb"])
                        for p in pol_a_exc
                        if p["budget_thb"] is not None
                    ),
                    2,
                ),
            }
        )
    rows.sort(
        key=lambda r: (
            -int(r["unique_projects"]),
            -float(r["total_budget_thb"]),
            str(r["agency"]),
        )
    )
    return rows


def _compute_budget_band_distribution(
    projects: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_band: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for p in projects:
        by_band[p["budget_band"]].append(p)

    rows: list[dict[str, Any]] = []
    for label, _lo, _hi in BUDGET_BANDS:
        group = by_band.get(label, [])
        evaluable = [p for p in group if _is_combined_evaluable(p)]
        a_exc_ids = {
            p["canonical_id"]
            for p in evaluable
            if p["policies"]["policy_a_current"]["excluded"]
        }
        rows.append(
            {
                "budget_band": label,
                "unique_projects": len(group),
                "evaluable_projects": len(evaluable),
                "total_budget_thb": round(
                    sum(
                        float(p["budget_thb"])
                        for p in group
                        if p["budget_thb"] is not None
                    ),
                    2,
                ),
                "policy_a_accepted": len(evaluable) - len(a_exc_ids),
                "policy_a_excluded": len(a_exc_ids),
                "policy_b_recovered": sum(
                    1
                    for p in evaluable
                    if p["canonical_id"] in a_exc_ids
                    and not p["policies"]["policy_b_it_maintenance"]["excluded"]
                ),
                "policy_c_recovered": sum(
                    1
                    for p in evaluable
                    if p["canonical_id"] in a_exc_ids
                    and not p["policies"]["policy_c_all_maintenance_scored"]["excluded"]
                ),
                "policy_d_recovered": sum(
                    1
                    for p in evaluable
                    if p["canonical_id"] in a_exc_ids
                    and not p["policies"]["policy_d_profile_specific"]["excluded"]
                ),
            }
        )
    return rows


def _compute_procurement_method_breakdown(
    projects: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_method: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    label_by_code: dict[str, str] = {}
    for p in projects:
        code = p["procurement_method_code"]
        by_method[code].append(p)
        label_by_code[code] = p["procurement_method"] or code

    rows: list[dict[str, Any]] = []
    for code, group in by_method.items():
        evaluable = [p for p in group if _is_combined_evaluable(p)]
        pol_a_acc = [
            p for p in evaluable if not p["policies"]["policy_a_current"]["excluded"]
        ]
        pol_a_exc = [
            p for p in evaluable if p["policies"]["policy_a_current"]["excluded"]
        ]
        pol_d_acc = [
            p
            for p in evaluable
            if not p["policies"]["policy_d_profile_specific"]["excluded"]
        ]
        rows.append(
            {
                "procurement_method_code": code,
                "procurement_method": label_by_code[code],
                "unique_projects": len(group),
                "pre_filter_projects": sum(
                    1 for p in group if p["data_origin"] == DATA_ORIGIN_PRE_FILTER
                ),
                "post_filter_projects": sum(
                    1 for p in group if p["data_origin"] == DATA_ORIGIN_POST_FILTER
                ),
                "stage_eligible_projects": sum(
                    1 for p in group if p["stage_eligibility"]["eligible"] is True
                ),
                "evaluable_projects": len(evaluable),
                "policy_a_accepted": len(pol_a_acc),
                "policy_a_excluded": len(pol_a_exc),
                "policy_d_accepted": len(pol_d_acc),
                "total_budget_thb": round(
                    sum(
                        float(p["budget_thb"])
                        for p in group
                        if p["budget_thb"] is not None
                    ),
                    2,
                ),
                "policy_a_excluded_budget_thb": round(
                    sum(
                        float(p["budget_thb"])
                        for p in pol_a_exc
                        if p["budget_thb"] is not None
                    ),
                    2,
                ),
            }
        )
    rows.sort(
        key=lambda r: (-int(r["unique_projects"]), str(r["procurement_method_code"]))
    )
    return rows


def _build_review_rows(
    population: Sequence[Mapping[str, Any]],
    *,
    include_ineligible_excluded: bool = False,
) -> list[dict[str, Any]]:
    """Build sanitized rows for ``di03_relevance_review.csv``."""
    review_rows: list[dict[str, Any]] = []
    for p in population:
        if p["data_origin"] == DATA_ORIGIN_DOWNLOADS_ONLY:
            continue
        pols = p["policies"]
        a_excl = pols["policy_a_current"]["excluded"]
        b_excl = pols["policy_b_it_maintenance"]["excluded"]
        c_excl = pols["policy_c_all_maintenance_scored"]["excluded"]
        d_excl = pols["policy_d_profile_specific"]["excluded"]

        flips: list[str] = []
        if a_excl and not b_excl:
            flips.append("B")
        if a_excl and not c_excl:
            flips.append("C")
        if a_excl and not d_excl:
            flips.append("D")

        stage_elig = p["stage_eligibility"]["eligible"]
        is_maintenance = "บำรุงรักษา" in pols["policy_a_current"]["matched_rules"]

        review_reason = ""
        if p["data_origin"] == DATA_ORIGIN_PRE_FILTER and stage_elig is True:
            if a_excl:
                review_reason = (
                    "excluded_pre_filter_stage_eligible_policy_flip"
                    if flips
                    else "excluded_pre_filter_stage_eligible"
                )
        elif p["data_origin"] == DATA_ORIGIN_POST_FILTER and stage_elig is not False:
            if a_excl:
                review_reason = (
                    "excluded_post_filter_index_policy_flip"
                    if flips
                    else "excluded_post_filter_index"
                )
        elif p["data_origin"] == DATA_ORIGIN_PRE_FILTER and stage_elig is False:
            if is_maintenance:
                review_reason = "diagnostic_pre_filter_maintenance_non_eligible_stage"
            elif include_ineligible_excluded and a_excl:
                review_reason = "excluded_pre_filter_ineligible_stage"

        if not review_reason:
            continue

        hr = p.get("human_review") or {}
        review_rows.append(
            {
                "canonical_id": p["canonical_id"],
                "project_number": p["project_number"] or "",
                "data_origin": p["data_origin"],
                "assigned_profile": p["assigned_profile"],
                "keywords": ";".join(p["keywords"]),
                "agency": p["agency"] or "",
                "purchasing_unit": p["purchasing_unit"] or "",
                "project_name": p["project_name"] or "",
                "budget_thb": ""
                if p["budget_thb"] is None
                else f"{float(p['budget_thb']):.2f}",
                "procurement_method": p["procurement_method"] or "",
                "source_status_text": p["source_status_text"] or "",
                "stage_eligibility_outcome": p["stage_eligibility"]["outcome"],
                "policy_a_decision": pols["policy_a_current"]["decision"],
                "policy_a_matched_rules": ";".join(
                    pols["policy_a_current"]["matched_rules"]
                ),
                "policy_b_decision": pols["policy_b_it_maintenance"]["decision"],
                "policy_c_decision": pols["policy_c_all_maintenance_scored"][
                    "decision"
                ],
                "policy_d_decision": pols["policy_d_profile_specific"]["decision"],
                "policy_flips": ",".join(flips),
                "review_reason": review_reason,
                "business_relevant": hr.get("business_relevant", ""),
                "business_category": hr.get("business_category", ""),
                "reviewer_notes": hr.get("reviewer_notes", ""),
            }
        )

    # Deterministic priority sort: pre_filter stage-eligible first, then post_filter, then diagnostic;
    # within each bucket sort by descending budget then canonical_id.
    reason_rank = {
        "excluded_pre_filter_stage_eligible_policy_flip": 0,
        "excluded_pre_filter_stage_eligible": 1,
        "excluded_post_filter_index_policy_flip": 2,
        "excluded_post_filter_index": 3,
        "diagnostic_pre_filter_maintenance_non_eligible_stage": 4,
        "excluded_pre_filter_ineligible_stage": 5,
    }
    review_rows.sort(
        key=lambda r: (
            reason_rank.get(r["review_reason"], 99),
            -(float(r["budget_thb"]) if r["budget_thb"] else -1.0),
            r["canonical_id"],
        )
    )
    return review_rows


def _render_review_csv(review_rows: Sequence[Mapping[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=list(REVIEW_CSV_COLUMNS),
        lineterminator="\n",
    )
    writer.writeheader()
    for row in review_rows:
        writer.writerow({col: row.get(col, "") for col in REVIEW_CSV_COLUMNS})
    return buf.getvalue()


def _render_policy_table(
    stratum: Mapping[str, Any], *, has_relevance_labels: bool
) -> list[str]:
    policies = stratum["policies"]
    lines: list[str] = []
    if has_relevance_labels:
        lines.extend(
            [
                "| Policy | Accepted | Excluded | Recovered vs A | Recovered Budget (THB) | Incr. Files / MB | FNR (Reviewed) | Recovered Rel. THB | Irrel. Burden Added |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
    else:
        lines.extend(
            [
                "| Policy | Accepted | Excluded | Recovered vs A | Accepted Budget (THB) | Recovered Budget (THB) | Est. Incr. Files / MB | Scoring Flagged |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )

    short_labels = {
        "policy_a_current": "Policy A (Current)",
        "policy_b_it_maintenance": "Policy B (IT/Data Maint.)",
        "policy_c_all_maintenance_scored": "Policy C (All Maint. + Score)",
        "policy_d_profile_specific": "Policy D (Profile-Specific)",
    }
    for key in _POLICY_ORDER:
        p = policies[key]
        wl = p["estimated_incremental_workload"]
        wl_str = (
            f"{wl['estimated_incremental_top_level_files']:.1f} / "
            f"{wl['estimated_incremental_download_mb']:.1f} MB"
        )
        if has_relevance_labels:
            rm = p.get("relevance_metrics") or {}
            fnr_val = rm.get("false_negative_rate")
            fnr_str = f"{fnr_val * 100:.1f}%" if fnr_val is not None else "n/a"
            rec_rel_thb = rm.get("recovered_relevant_budget_thb", 0.0)
            irrel_added = rm.get("irrelevant_review_burden_added", 0)
            lines.append(
                f"| {short_labels[key]} | {p['accepted_projects']} | {p['excluded_projects']} | "
                f"{p['recovered_projects']} | {p['recovered_budget_thb']:,.2f} | {wl_str} | "
                f"{fnr_str} | {rec_rel_thb:,.2f} | {irrel_added} |"
            )
        else:
            lines.append(
                f"| {short_labels[key]} | {p['accepted_projects']} | {p['excluded_projects']} | "
                f"{p['recovered_projects']} | {p['accepted_budget_thb']:,.2f} | "
                f"{p['recovered_budget_thb']:,.2f} | {wl_str} | "
                f"{p['flagged_for_relevance_scoring_count']} |"
            )
    return lines


def _render_summary_markdown(comparison: Mapping[str, Any]) -> str:
    pop = comparison["population_summary"]
    origins = pop["by_data_origin"]
    strata = comparison["policy_comparison_by_stratum"]
    has_rel = bool(comparison["relevance_review_summary"]["relevance_csv_provided"])
    wl = comparison["workload_baseline"]

    lines: list[str] = [
        "# DI-03 (COL-02): Keyword Exclusion & Opportunity-Loss Audit Summary",
        "",
        f"- **Schema version:** `{comparison['schema_version']}`",
        f"- **Tool version:** `{comparison['tool_version']}`",
        f"- **Inputs processed:** {comparison['input_counts']['di01_bundles']} DI-01 bundle(s), "
        f"{comparison['input_counts']['search_rows_snapshots']} pre-filter search_rows snapshot(s), "
        f"{comparison['input_counts']['crawl_reports']} crawl report(s), "
        f"{'1' if has_rel else '0'} human relevance CSV",
        f"- **Workload sizing baseline:** {wl['avg_top_level_files_per_project']:.2f} top-level files/project, "
        f"{wl['avg_total_occurrences_per_project']:.2f} total occurrences/project, "
        f"{wl['avg_download_mb_per_project']:.2f} MB/project (`{wl['source']}`, n={wl['sample_project_count']})",
        "",
        "## 1. Deduplicated Population & Data-Origin Provenance",
        "",
        "| Population Segment (`data_origin`) | Unique Canonical Projects | Stage-Eligible | Budget Known | Combined Budget (THB) |",
        "|---|---:|---:|---:|---:|",
        f"| `pre_filter_search_row` | {origins['pre_filter_search_row']['projects']} | "
        f"{origins['pre_filter_search_row']['stage_eligible']} | "
        f"{origins['pre_filter_search_row']['with_budget']} | "
        f"{origins['pre_filter_search_row']['total_budget_thb']:,.2f} |",
        f"| `post_filter_index` | {origins['post_filter_index']['projects']} | "
        f"{origins['post_filter_index']['stage_eligible']} | "
        f"{origins['post_filter_index']['with_budget']} | "
        f"{origins['post_filter_index']['total_budget_thb']:,.2f} |",
        f"| `downloads_only` | {origins['downloads_only']['projects']} | "
        f"{origins['downloads_only']['stage_eligible']} | "
        f"{origins['downloads_only']['with_budget']} | "
        f"{origins['downloads_only']['total_budget_thb']:,.2f} |",
        f"| **Total deduplicated population** | **{pop['total_unique_projects']}** | "
        f"**{pop['stage_eligible_projects']}** | "
        f"**{pop['projects_with_budget']}** | "
        f"**{pop['total_budget_thb']:,.2f}** |",
        "",
    ]

    if pop["malformed_rows_skipped_count"] > 0:
        lines.append(
            f"> **Data-quality note:** Skipped {pop['malformed_rows_skipped_count']} malformed "
            f"non-project header artifact(s) during ingestion so denominators remain unpolluted."
        )
        lines.append("")

    if comparison["sample_limit_warnings"]:
        lines.extend(["## 2. Sample Limits & Decision D-10 Caveats", ""])
        for warning in comparison["sample_limit_warnings"]:
            lines.append(f"- {warning}")
        lines.append("")

    lines.extend(
        [
            "## 3. Policy A / B / C / D Comparison",
            "",
            "### 3.1 Pre-Filter Stage-Eligible Denominator (`pre_filter_stage_eligible` — Primary Opportunity-Loss View)",
            "",
            f"- Eligible projects: **{strata['pre_filter_stage_eligible']['total_projects']}** "
            f"(invitation-stage: {pop['pre_filter_invitation_stage_projects']}, "
            f"pre-award TOR/draft/pricing: {pop['pre_filter_pre_award_stage_projects']}); "
            f"combined budget: **{strata['pre_filter_stage_eligible']['total_budget_thb']:,.2f} THB**",
            "",
        ]
    )
    lines.extend(
        _render_policy_table(
            strata["pre_filter_stage_eligible"], has_relevance_labels=has_rel
        )
    )

    lines.extend(
        [
            "",
            "### 3.2 Post-Filter Index Stratum (`post_filter_index` — Non-Denominated Historical Reference)",
            "",
            f"- Projects: **{strata['post_filter_index']['total_projects']}** "
            f"(stage status unrecorded in historical Excel/manifest exports; NOT a full pre-filter denominator); "
            f"combined budget: **{strata['post_filter_index']['total_budget_thb']:,.2f} THB**",
            "",
        ]
    )
    lines.extend(
        _render_policy_table(strata["post_filter_index"], has_relevance_labels=has_rel)
    )

    lines.extend(
        [
            "",
            "### 3.3 Combined Evaluable View (`combined_evaluable` — Mixed-Origin Reference Only)",
            "",
            f"- Projects: **{strata['combined_evaluable']['total_projects']}** "
            f"(`pre_filter_stage_eligible` + `post_filter_index` excluding confirmed stage-ineligible rows); "
            f"combined budget: **{strata['combined_evaluable']['total_budget_thb']:,.2f} THB**",
            "",
        ]
    )
    lines.extend(
        _render_policy_table(strata["combined_evaluable"], has_relevance_labels=has_rel)
    )

    lines.extend(
        [
            "",
            "### 3.4 Pre-Filter All Rows Diagnostic (`pre_filter_all_rows`, incl. Post-Award / Unstaged)",
            "",
            f"- All pre-filter rows: **{strata['pre_filter_all_rows']['total_projects']}** "
            f"(shows rules matching post-award or `-`-status rows separately from stage-eligible capture).",
            "",
        ]
    )
    lines.extend(
        _render_policy_table(
            strata["pre_filter_all_rows"], has_relevance_labels=has_rel
        )
    )

    lines.extend(
        [
            "",
            "## 4. Keyword Effectiveness & Overlap",
            "",
            "| Keyword | Profiles | Unique | Pre-Filter | Post-Filter | Stage-Elig. | Pol. A Acc. | Pol. A Excl. | Pol. D Acc. | Pol. A Excl. Budget (THB) |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in comparison["keyword_effectiveness"]:
        profs = ",".join(row["profiles"]) or "unassigned"
        lines.append(
            f"| `{row['keyword']}` | `{profs}` | {row['unique_projects']} | "
            f"{row['pre_filter_projects']} | {row['post_filter_projects']} | "
            f"{row['stage_eligible_projects']} | {row['policy_a_accepted']} | "
            f"{row['policy_a_excluded']} | {row['policy_d_accepted']} | "
            f"{row['policy_a_excluded_budget_thb']:,.2f} |"
        )

    overlap = comparison["keyword_overlap"]
    lines.extend(
        [
            "",
            f"- **Projects matched by multiple keywords:** {overlap['multi_keyword_project_count']}",
        ]
    )
    if overlap["overlapping_pairs"]:
        lines.extend(
            [
                "",
                "| Keyword A | Keyword B | Shared Projects |",
                "|---|---|---:|",
            ]
        )
        for pair in overlap["overlapping_pairs"][:15]:
            lines.append(
                f"| `{pair['keyword_a']}` | `{pair['keyword_b']}` | {pair['shared_projects']} |"
            )

    lines.extend(
        [
            "",
            "## 5. Procurement-Method Breakdown",
            "",
            "| Method | Unique | Pre-Filter | Stage-Elig. | Pol. A Acc. | Pol. A Excl. | Pol. D Acc. | Total Budget (THB) | Pol. A Excl. Budget (THB) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in comparison["procurement_method_breakdown"]:
        lines.append(
            f"| `{row['procurement_method']}` | {row['unique_projects']} | "
            f"{row['pre_filter_projects']} | {row['stage_eligible_projects']} | "
            f"{row['policy_a_accepted']} | {row['policy_a_excluded']} | "
            f"{row['policy_d_accepted']} | {row['total_budget_thb']:,.2f} | "
            f"{row['policy_a_excluded_budget_thb']:,.2f} |"
        )

    lines.extend(
        [
            "",
            "## 6. Budget-Band Distribution",
            "",
            "| Budget Band | Unique | Evaluable | Total Budget (THB) | Pol. A Acc. | Pol. A Excl. | Pol. B Rec. | Pol. C Rec. | Pol. D Rec. |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in comparison["budget_band_distribution"]:
        lines.append(
            f"| `{row['budget_band']}` | {row['unique_projects']} | {row['evaluable_projects']} | "
            f"{row['total_budget_thb']:,.2f} | {row['policy_a_accepted']} | "
            f"{row['policy_a_excluded']} | {row['policy_b_recovered']} | "
            f"{row['policy_c_recovered']} | {row['policy_d_recovered']} |"
        )

    lines.extend(
        [
            "",
            "## 7. Top Agencies (by Unique Projects & Budget)",
            "",
            "| Agency | Unique | Stage-Elig. | Pol. A Acc. | Pol. A Excl. | Pol. D Acc. | Total Budget (THB) |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for row in comparison["agency_distribution"][:20]:
        lines.append(
            f"| {row['agency']} | {row['unique_projects']} | {row['stage_eligible_projects']} | "
            f"{row['policy_a_accepted']} | {row['policy_a_excluded']} | "
            f"{row['policy_d_accepted']} | {row['total_budget_thb']:,.2f} |"
        )

    rev = comparison["relevance_review_summary"]
    lines.extend(
        [
            "",
            "## 8. Human Relevance Review Sheet (`di03_relevance_review.csv`) & Sanitization Gate",
            "",
            f"- **Review sheet rows exported:** {rev['review_sheet_row_count']}",
            f"- **Human labels applied:** {rev['labeled_projects_matched']} "
            f"(yes={rev['label_counts'].get('yes', 0)}, no={rev['label_counts'].get('no', 0)}, "
            f"unsure={rev['label_counts'].get('unsure', 0)})",
            "",
            "| Sanitization Redaction Category | Count |",
            "|---|---:|",
        ]
    )
    for k, v in sorted(comparison["sanitization_stats"].items()):
        lines.append(f"| `{k}` | {v} |")
    lines.append("")
    return "\n".join(lines)


def _load_policy_d_config_file(config_path: Path) -> dict[str, PolicyDProfileRule]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(
            "Policy D config JSON must be an object mapping profile -> rule object."
        )
    merged = dict(DEFAULT_POLICY_D_CONFIG)
    for prof_name, entry in raw.items():
        if not isinstance(entry, Mapping):
            continue
        norm_prof = str(prof_name).strip().casefold()
        raw_rules = (
            entry["exclusion_rules"]
            if entry.get("exclusion_rules") is not None
            else DEFAULT_EXCLUSION_RULES
        )
        merged[norm_prof] = PolicyDProfileRule(
            profile=norm_prof,
            business_category=_normalize_str(entry.get("business_category"))
            or norm_prof,
            exclusion_rules=tuple(
                _normalize_str(r) for r in raw_rules if _normalize_str(r)
            ),
            allow_it_maintenance=bool(entry.get("allow_it_maintenance", False)),
            allow_all_maintenance_with_flag=bool(
                entry.get("allow_all_maintenance_with_flag", False)
            ),
            specific_method_min_budget_thb=_parse_budget(
                entry.get("specific_method_min_budget_thb")
            ),
            flag_recovered_for_scoring=bool(
                entry.get("flag_recovered_for_scoring", False)
            ),
        )
    return merged


def analyze_opportunity_loss(
    *,
    di01_bundle_paths: Sequence[Path] = (),
    search_rows_paths: Sequence[Path] = (),
    crawl_report_paths: Sequence[Path] = (),
    relevance_csv_path: Path | None = None,
    base_exclusion_rules: Sequence[str] = DEFAULT_EXCLUSION_RULES,
    it_data_markers: Sequence[str] = IT_DATA_MARKERS,
    policy_d_config: Mapping[str, PolicyDProfileRule] | None = None,
    include_ineligible_excluded_in_review_csv: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any], str, str]:
    """Run deterministic offline DI-03 opportunity-loss analysis.

    Returns ``(population_records, policy_comparison_dict, summary_md, review_csv_text)``.
    """
    stats = SanitizationStats()
    all_input_paths = [
        *(Path(p).resolve() for p in di01_bundle_paths),
        *(Path(p).resolve() for p in search_rows_paths),
        *(Path(p).resolve() for p in crawl_report_paths),
        *([Path(relevance_csv_path).resolve()] if relevance_csv_path else []),
    ]
    extra_home_prefixes = [str(p) for p in all_input_paths]

    projects_by_cid: dict[str, _PopulationProject] = {}
    top_level_bytes_by_cid: dict[str, int] = {}
    malformed_rows_skipped: list[str] = []
    snapshot_diagnostics: list[dict[str, Any]] = []

    di01_projects_loaded = 0
    for bundle_path in sorted((Path(p) for p in di01_bundle_paths), key=str):
        res = _load_di01_bundle(
            bundle_path,
            projects_by_cid=projects_by_cid,
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
            top_level_bytes_by_cid=top_level_bytes_by_cid,
            malformed_rows_skipped=malformed_rows_skipped,
        )
        di01_projects_loaded += res["di01_projects_loaded"]

    search_rows_loaded = 0
    for sr_path in sorted((Path(p) for p in search_rows_paths), key=str):
        raw_snapshot = json.loads(sr_path.read_text(encoding="utf-8"))
        if not isinstance(raw_snapshot, Mapping):
            continue
        parsed_rows, snap_meta = parse_search_rows_snapshot(
            raw_snapshot, stats=stats, extra_home_prefixes=extra_home_prefixes
        )
        for proj in parsed_rows:
            _merge_project(projects_by_cid, proj)
            search_rows_loaded += 1
        snapshot_diagnostics.append(
            {
                "snapshot_name": sanitize_text(
                    sr_path.name, stats, extra_home_prefixes=extra_home_prefixes
                ),
                **snap_meta,
            }
        )

    crawl_report_rows_loaded = 0
    for cr_path in sorted((Path(p) for p in crawl_report_paths), key=str):
        crawl_report_rows_loaded += _load_crawl_report_pre_filter(
            cr_path,
            projects_by_cid=projects_by_cid,
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
            malformed_rows_skipped=malformed_rows_skipped,
        )

    rel_by_cid: dict[str, RelevanceLabel] = {}
    rel_by_pn: dict[str, RelevanceLabel] = {}
    if relevance_csv_path is not None:
        rel_by_cid, rel_by_pn = _load_relevance_csv(
            Path(relevance_csv_path),
            stats=stats,
            extra_home_prefixes=extra_home_prefixes,
        )

    active_d_cfg = policy_d_config or DEFAULT_POLICY_D_CONFIG
    population_records: list[dict[str, Any]] = []
    label_counts: Counter[str] = Counter()
    labeled_projects_matched = 0

    for cid in sorted(projects_by_cid.keys()):
        acc = projects_by_cid[cid]
        kws_sorted = sorted(acc.keywords)
        matched_profiles, assigned_profile = _resolve_profiles_for_keywords(kws_sorted)
        stage_info = _evaluate_stage_eligibility(
            acc.source_status_text, prelim_pricing_flag=acc.reported_prelim_pricing
        )
        method_code, method_label, method_source = infer_procurement_method(
            explicit_method=acc.procurement_method_explicit,
            project_name=acc.project_name or acc.search_name,
        )
        policies = evaluate_policies_for_project(
            project_name=acc.project_name or acc.search_name,
            agency=acc.agency,
            procurement_method=acc.procurement_method_explicit or method_label,
            budget_thb=acc.budget_thb,
            keywords=kws_sorted,
            base_exclusion_rules=base_exclusion_rules,
            it_data_markers=it_data_markers,
            policy_d_config=active_d_cfg,
        )

        # Attach optional human review label
        review_label = rel_by_cid.get(cid)
        if review_label is None and acc.project_number:
            review_label = rel_by_pn.get(acc.project_number)
        human_review: dict[str, Any] | None = None
        if review_label is not None:
            labeled_projects_matched += 1
            label_counts[review_label.business_relevant] += 1
            human_review = asdict(review_label)

        aliases = [
            {"alias_type": a_type, "alias_value": a_val}
            for a_type, a_val in build_project_aliases(
                project_number=acc.project_number,
                search_name=acc.search_name,
                detail_name=acc.project_name,
                organization_name=acc.agency,
                project_name=acc.project_name or acc.search_name,
                proposal_submission_date=acc.proposal_submission_date,
                budget_amount=acc.budget_thb,
            )
        ]

        population_records.append(
            {
                "record_type": "di03_project",
                "schema_version": SCHEMA_VERSION,
                "canonical_id": cid,
                "canonical_fingerprint": acc.canonical_fingerprint(),
                "project_number": acc.project_number or None,
                "aliases": aliases,
                "data_origin": acc.data_origin,
                "source_origins": sorted(acc.source_origins),
                "source_inputs": sorted(acc.source_inputs),
                "project_name": acc.project_name or acc.search_name or None,
                "agency": acc.agency or None,
                "purchasing_unit": acc.purchasing_unit or None,
                "keyword": kws_sorted[0] if kws_sorted else None,
                "keywords": kws_sorted,
                "matched_profiles": matched_profiles,
                "assigned_profile": assigned_profile,
                "declared_site_year": acc.declared_site_year,
                "budget_thb": acc.budget_thb,
                "budget_band": classify_budget_band(acc.budget_thb),
                "proposal_submission_date": acc.proposal_submission_date or None,
                "procurement_method": method_label
                if method_code != "unspecified"
                else None,
                "procurement_method_code": method_code,
                "procurement_method_source": method_source,
                "source_status_text": acc.source_status_text or None,
                "stage_eligibility": stage_info,
                "top_level_artifact_count": acc.top_level_artifact_count,
                "total_artifact_occurrence_count": acc.total_artifact_occurrence_count,
                "policies": policies,
                "human_review": human_review,
            }
        )

    # Final sanitization pass over population records
    sanitized_population = [
        sanitize_value(rec, stats, extra_home_prefixes=extra_home_prefixes)
        for rec in population_records
    ]

    workload_baseline = _compute_workload_baseline(
        sanitized_population, top_level_bytes_by_cid
    )

    # Partition into explicit non-conflated strata
    pre_filter_all = [
        p for p in sanitized_population if p["data_origin"] == DATA_ORIGIN_PRE_FILTER
    ]
    pre_filter_eligible = [
        p for p in pre_filter_all if p["stage_eligibility"]["eligible"] is True
    ]
    post_filter_rows = [
        p for p in sanitized_population if p["data_origin"] == DATA_ORIGIN_POST_FILTER
    ]
    post_filter_evaluable = [
        p for p in post_filter_rows if p["stage_eligibility"]["eligible"] is not False
    ]
    downloads_only_rows = [
        p
        for p in sanitized_population
        if p["data_origin"] == DATA_ORIGIN_DOWNLOADS_ONLY
    ]
    combined_evaluable = [p for p in sanitized_population if _is_combined_evaluable(p)]

    def _origin_stats(group: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return {
            "projects": len(group),
            "stage_eligible": sum(
                1 for p in group if p["stage_eligibility"]["eligible"] is True
            ),
            "with_budget": sum(1 for p in group if p["budget_thb"] is not None),
            "total_budget_thb": round(
                sum(
                    float(p["budget_thb"]) for p in group if p["budget_thb"] is not None
                ),
                2,
            ),
        }

    pre_filter_keywords = sorted(
        {kw for p in pre_filter_all for kw in (p.get("keywords") or [])}
    )
    sample_limit_warnings: list[str] = []
    if not pre_filter_all:
        sample_limit_warnings.append(
            "Zero pre-filter search rows were provided; post-filter index rows alone cannot establish pre-filter opportunity-loss rates for D-10."
        )
    elif len(pre_filter_keywords) < 3:
        sample_limit_warnings.append(
            f"Pre-filter coverage is limited to {len(pre_filter_keywords)} keyword(s) "
            f"({', '.join(pre_filter_keywords) or 'unspecified'}) and "
            f"{len(pre_filter_eligible)} stage-eligible projects out of {len(pre_filter_all)} raw pre-filter rows; "
            "do not extrapolate system-wide false-negative rates across all 12 TOR / 5 LUE keywords until multi-keyword pre-filter exports are collected."
        )
    if post_filter_rows:
        sample_limit_warnings.append(
            f"{len(post_filter_rows)} post-filter index projects lack captured pre-filter stage status and excluded-sibling denominators; keep post-filter metrics separate from pre-filter capture rates."
        )
    if relevance_csv_path is None or labeled_projects_matched == 0:
        sample_limit_warnings.append(
            "Human business relevance labels (--relevance-csv) are not yet populated; complete di03_relevance_review.csv to measure verified false-negative rate and irrelevant review burden before closing D-10 / PR-C6."
        )
    if any(
        s.get("egp_results_found_reported")
        and s.get("raw_rows_scanned", 0) < s["egp_results_found_reported"]
        for s in snapshot_diagnostics
    ):
        sample_limit_warnings.append(
            "At least one pre-filter search_rows snapshot scanned fewer rows than the total e-GP results reported on the search page (page-cap truncation)."
        )

    has_relevance = relevance_csv_path is not None and labeled_projects_matched > 0
    review_rows = _build_review_rows(
        sanitized_population,
        include_ineligible_excluded=include_ineligible_excluded_in_review_csv,
    )
    review_csv_text = _render_review_csv(review_rows)

    policy_comparison: dict[str, Any] = {
        "record_type": "di03_policy_comparison",
        "schema_version": SCHEMA_VERSION,
        "tool_version": TOOL_VERSION,
        "input_counts": {
            "di01_bundles": len(di01_bundle_paths),
            "di01_projects_loaded": di01_projects_loaded,
            "search_rows_snapshots": len(search_rows_paths),
            "search_rows_loaded": search_rows_loaded,
            "crawl_reports": len(crawl_report_paths),
            "crawl_report_rows_loaded": crawl_report_rows_loaded,
            "relevance_csv_provided": relevance_csv_path is not None,
        },
        "snapshot_diagnostics": snapshot_diagnostics,
        "policy_definitions": {
            "base_exclusion_rules": list(base_exclusion_rules),
            "it_data_markers": list(it_data_markers),
            "policy_d_profiles": {
                k: asdict(v) for k, v in sorted(active_d_cfg.items())
            },
        },
        "workload_baseline": asdict(workload_baseline),
        "population_summary": {
            "total_unique_projects": len(sanitized_population),
            "stage_eligible_projects": sum(
                1
                for p in sanitized_population
                if p["stage_eligibility"]["eligible"] is True
            ),
            "pre_filter_invitation_stage_projects": sum(
                1
                for p in pre_filter_all
                if p["stage_eligibility"]["outcome"] == "eligible_invitation"
            ),
            "pre_filter_pre_award_stage_projects": sum(
                1
                for p in pre_filter_all
                if p["stage_eligibility"]["outcome"] == "eligible_pre_award"
            ),
            "projects_with_budget": sum(
                1 for p in sanitized_population if p["budget_thb"] is not None
            ),
            "total_budget_thb": round(
                sum(
                    float(p["budget_thb"])
                    for p in sanitized_population
                    if p["budget_thb"] is not None
                ),
                2,
            ),
            "malformed_rows_skipped_count": len(malformed_rows_skipped),
            "by_data_origin": {
                DATA_ORIGIN_PRE_FILTER: _origin_stats(pre_filter_all),
                DATA_ORIGIN_POST_FILTER: _origin_stats(post_filter_rows),
                DATA_ORIGIN_DOWNLOADS_ONLY: _origin_stats(downloads_only_rows),
            },
            "stage_eligibility_counts": dict(
                sorted(
                    Counter(
                        p["stage_eligibility"]["outcome"] for p in sanitized_population
                    ).items()
                )
            ),
        },
        "sample_limit_warnings": sample_limit_warnings,
        "policy_comparison_by_stratum": {
            "pre_filter_stage_eligible": _summarize_stratum_policies(
                pre_filter_eligible,
                workload_baseline=workload_baseline,
                has_relevance_labels=has_relevance,
            ),
            "pre_filter_all_rows": _summarize_stratum_policies(
                pre_filter_all,
                workload_baseline=workload_baseline,
                has_relevance_labels=has_relevance,
            ),
            "post_filter_index": _summarize_stratum_policies(
                post_filter_evaluable,
                workload_baseline=workload_baseline,
                has_relevance_labels=has_relevance,
            ),
            "combined_evaluable": _summarize_stratum_policies(
                combined_evaluable,
                workload_baseline=workload_baseline,
                has_relevance_labels=has_relevance,
            ),
        },
        "keyword_effectiveness": _compute_keyword_effectiveness(
            sanitized_population, has_relevance_labels=has_relevance
        ),
        "keyword_overlap": _compute_keyword_overlap_matrix(sanitized_population),
        "agency_distribution": _compute_agency_distribution(sanitized_population),
        "budget_band_distribution": _compute_budget_band_distribution(
            sanitized_population
        ),
        "procurement_method_breakdown": _compute_procurement_method_breakdown(
            sanitized_population
        ),
        "relevance_review_summary": {
            "relevance_csv_provided": relevance_csv_path is not None,
            "labeled_projects_matched": labeled_projects_matched,
            "label_counts": dict(sorted(label_counts.items())),
            "review_sheet_row_count": len(review_rows),
        },
        "sanitization_stats": stats.to_dict(),
    }

    sanitized_comparison = sanitize_value(
        policy_comparison, stats, extra_home_prefixes=extra_home_prefixes
    )
    sanitized_comparison["sanitization_stats"] = stats.to_dict()

    summary_md = _render_summary_markdown(sanitized_comparison)

    # Fail-closed leak verification before returning any artifact
    pop_jsonl_preview = "\n".join(
        json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for r in sanitized_population
    )
    comp_json_preview = json.dumps(
        sanitized_comparison, ensure_ascii=False, sort_keys=True, indent=2
    )
    verify_no_leaks(pop_jsonl_preview, extra_forbidden_literals=extra_home_prefixes)
    verify_no_leaks(comp_json_preview, extra_forbidden_literals=extra_home_prefixes)
    verify_no_leaks(summary_md, extra_forbidden_literals=extra_home_prefixes)
    verify_no_leaks(review_csv_text, extra_forbidden_literals=extra_home_prefixes)

    return sanitized_population, sanitized_comparison, summary_md, review_csv_text


def write_di03_outputs(
    *,
    output_dir: Path,
    population_records: Sequence[Mapping[str, Any]],
    policy_comparison: Mapping[str, Any],
    summary_md: str,
    review_csv_text: str,
) -> tuple[Path, Path, Path, Path]:
    """Write all four DI-03 outputs atomically after passing fail-closed sanitization verification."""
    out_dir = Path(output_dir)

    pop_body = "\n".join(
        json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for r in population_records
    ) + ("\n" if population_records else "")
    comp_body = (
        json.dumps(policy_comparison, ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )

    verify_no_leaks(pop_body)
    verify_no_leaks(comp_body)
    verify_no_leaks(summary_md)
    verify_no_leaks(review_csv_text)

    out_dir.mkdir(parents=True, exist_ok=True)
    pop_path = out_dir / "di03_population.jsonl"
    comp_path = out_dir / "di03_policy_comparison.json"
    summary_path = out_dir / "di03_summary.md"
    review_path = out_dir / "di03_relevance_review.csv"

    _atomic_write_text(pop_path, pop_body)
    _atomic_write_text(comp_path, comp_body)
    _atomic_write_text(summary_path, summary_md)
    _atomic_write_text(review_path, review_csv_text)
    return pop_path, comp_path, summary_path, review_path


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "DI-03 (COL-02): Offline keyword exclusion & opportunity-loss audit "
            "and Policy A/B/C/D simulator."
        )
    )
    parser.add_argument(
        "--di01-bundle",
        action="append",
        default=[],
        type=Path,
        help="Path to a sanitized di01_bundle.jsonl file. Repeatable.",
    )
    parser.add_argument(
        "--search-rows",
        action="append",
        default=[],
        type=Path,
        help="Path to a pre-filter search_rows_*.json diagnostic snapshot. Repeatable.",
    )
    parser.add_argument(
        "--crawl-report",
        action="append",
        default=[],
        type=Path,
        help="Path to an optional pre-filter crawl_report.json or .jsonl. Repeatable.",
    )
    parser.add_argument(
        "--relevance-csv",
        default=None,
        type=Path,
        help="Optional human relevance review CSV (business_relevant: yes|no|unsure).",
    )
    parser.add_argument(
        "--policy-d-config",
        default=None,
        type=Path,
        help="Optional JSON file overriding Policy D per-profile exclusion rules.",
    )
    parser.add_argument(
        "--include-ineligible-in-review-csv",
        action="store_true",
        help="Also include stage-ineligible excluded pre-filter rows in di03_relevance_review.csv.",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help=(
            "Destination directory for DI-03 outputs. For real evidence runs, MUST "
            "point to an untracked private directory outside git."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if not (args.di01_bundle or args.search_rows or args.crawl_report):
        print(
            "Error: provide at least one of --di01-bundle, --search-rows, or --crawl-report.",
            file=sys.stderr,
        )
        return 2

    policy_d_cfg = (
        _load_policy_d_config_file(args.policy_d_config)
        if args.policy_d_config is not None
        else None
    )

    pop_records, policy_comp, summary_md, review_csv = analyze_opportunity_loss(
        di01_bundle_paths=args.di01_bundle,
        search_rows_paths=args.search_rows,
        crawl_report_paths=args.crawl_report,
        relevance_csv_path=args.relevance_csv,
        policy_d_config=policy_d_cfg,
        include_ineligible_excluded_in_review_csv=args.include_ineligible_in_review_csv,
    )
    pop_path, comp_path, summary_path, review_path = write_di03_outputs(
        output_dir=args.output_dir,
        population_records=pop_records,
        policy_comparison=policy_comp,
        summary_md=summary_md,
        review_csv_text=review_csv,
    )
    print(
        f"DI-03 complete: {len(pop_records)} unique canonical projects -> "
        f"{pop_path.name}, {comp_path.name}, {summary_path.name}, {review_path.name}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
