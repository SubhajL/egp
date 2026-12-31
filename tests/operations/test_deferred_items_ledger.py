"""Offline contract validator for docs/DEFERRED_ITEMS_LEDGER.md."""

from __future__ import annotations

from pathlib import Path
import re

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
LEDGER_PATH = REPO_ROOT / "docs/DEFERRED_ITEMS_LEDGER.md"

ITEM_COLUMNS = (
    "ID",
    "Origin",
    "Severity",
    "Category",
    "Status",
    "Owner",
    "Target",
    "Summary & risk boundary",
)
CLOSURE_COLUMNS = (
    "ID",
    "Evidence",
    "Done criterion",
    "Resolution",
)

ID_RE = re.compile(r"^DEF-[A-Z0-9]+(?:-[A-Z0-9]+)+$")
TYPED_REF_RE = re.compile(r"`(repo|local|pr|advisory):([^`]+)`")
ADVISORY_ID_RE = re.compile(
    r"^(?:GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}|CVE-\d{4}-\d{4,})$"
)
CLOSING_REF_RE = re.compile(r"(?:PR\s*#\d+|`[0-9a-f]{7,40}`)")
FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"[a-z][a-z0-9+.-]*://[^\s/@:`]+:[^\s/@`]+@"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

ALLOWED_SEVERITIES = frozenset({"critical", "high", "medium", "low"})
ALLOWED_CATEGORIES = frozenset(
    {
        "bug-polish",
        "dependency-advisory",
        "security-containment",
        "architecture-phase2",
        "architecture-phase3",
        "ui-followup",
        "test-hygiene",
        "ops-governance",
    }
)
ALLOWED_STATUSES = frozenset(
    {
        "open",
        "scheduled",
        "in-progress",
        "deferred-upstream",
        "closed",
        "wontfix-approved",
    }
)
ACTIVE_STATUSES = frozenset({"open", "scheduled", "in-progress", "deferred-upstream"})


def _is_escaped_at(text: str, index: int) -> bool:
    backslashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return (backslashes % 2) == 1


def _split_gfm_row(line: str, *, heading: str, row_label: str) -> list[str]:
    if (
        len(line) < 2
        or not line.startswith("|")
        or not line.endswith("|")
        or _is_escaped_at(line, len(line) - 1)
    ):
        raise ValueError(
            f"{row_label} under {heading!r} must start and end with an unescaped '|'"
        )
    inner = line[1:-1]
    cells: list[str] = []
    buf: list[str] = []
    idx = 0
    while idx < len(inner):
        ch = inner[idx]
        if ch == "\\" and idx + 1 < len(inner) and inner[idx + 1] == "|":
            buf.append("|")
            idx += 2
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf = []
            idx += 1
            continue
        buf.append(ch)
        idx += 1
    cells.append("".join(buf).strip())
    return cells


def _extract_section_body(body: str, heading: str) -> str:
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    heading_re = re.compile(rf"^## {re.escape(heading)}[ \t]*$", re.MULTILINE)
    matches = list(heading_re.finditer(normalized))
    if len(matches) != 1:
        raise ValueError(f"missing or duplicate heading: {heading}")
    start = matches[0].end()
    next_heading = re.search(r"^## ", normalized[start:], re.MULTILINE)
    if next_heading is None:
        return normalized[start:]
    return normalized[start : start + next_heading.start()]


def _parse_markdown_table(
    body: str,
    heading: str,
    expected_columns: tuple[str, ...],
) -> dict[str, dict[str, str]]:
    section = _extract_section_body(body, heading)
    lines = [
        line.strip() for line in section.splitlines() if line.strip().startswith("|")
    ]
    if len(lines) < 3:
        raise ValueError(
            f"table under {heading!r} must have header, separator, and rows"
        )
    header_cells = _split_gfm_row(lines[0], heading=heading, row_label="header")
    separator_cells = _split_gfm_row(lines[1], heading=heading, row_label="separator")
    if tuple(header_cells) != expected_columns:
        raise ValueError(
            f"invalid columns for {heading!r}: expected {expected_columns}, got {tuple(header_cells)}"
        )
    if len(separator_cells) != len(expected_columns) or not all(
        re.fullmatch(r":?-{3,}:?", cell) for cell in separator_cells
    ):
        raise ValueError(f"invalid markdown table separator under {heading!r}")

    records: dict[str, dict[str, str]] = {}
    for row_index, raw_line in enumerate(lines[2:], start=1):
        values = _split_gfm_row(raw_line, heading=heading, row_label=f"row {row_index}")
        if len(values) != len(expected_columns):
            raise ValueError(
                f"row {row_index} under {heading!r} has {len(values)} cells, expected {len(expected_columns)}"
            )
        if not all(values):
            raise ValueError(f"row {row_index} under {heading!r} has an empty cell")
        record = dict(zip(expected_columns, values, strict=True))
        item_id = record["ID"]
        if not ID_RE.fullmatch(item_id):
            raise ValueError(f"invalid deferred item ID: {item_id!r}")
        if item_id in records:
            raise ValueError(f"duplicate deferred item ID under {heading!r}: {item_id}")
        records[item_id] = record
    return records


def _validate_typed_evidence(
    *,
    item_id: str,
    evidence: str,
    resolved_root: Path,
) -> None:
    refs = TYPED_REF_RE.findall(evidence)
    if not refs:
        raise ValueError(
            f"{item_id}: Evidence must include at least one typed ref (`repo:`, `local:`, `pr:`, or `advisory:`)"
        )
    for kind, target in refs:
        if not target or target != target.strip():
            raise ValueError(
                f"{item_id}: blank or whitespace-padded {kind}: reference {target!r}"
            )
        if kind == "repo":
            rel_path = Path(target)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise ValueError(f"{item_id}: unsafe repo reference path {target!r}")
            try:
                resolved_candidate = (resolved_root / rel_path).resolve(strict=True)
            except OSError as exc:
                raise ValueError(
                    f"{item_id}: repo reference does not exist: {target!r}"
                ) from exc
            if not resolved_candidate.is_relative_to(resolved_root):
                raise ValueError(
                    f"{item_id}: unsafe repo reference path escapes repo root: {target!r}"
                )
            if not resolved_candidate.is_file():
                raise ValueError(
                    f"{item_id}: repo reference is not a regular file: {target!r}"
                )
        elif kind == "local":
            rel_path = Path(target)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise ValueError(f"{item_id}: unsafe local reference path {target!r}")
        elif kind == "pr":
            if not re.fullmatch(r"#\d+", target):
                raise ValueError(
                    f"{item_id}: invalid pr reference {target!r} (expected `#<number>`)"
                )
        elif kind == "advisory":
            if not ADVISORY_ID_RE.fullmatch(target):
                raise ValueError(
                    f"{item_id}: invalid advisory reference {target!r} (expected GHSA-... or CVE-...)"
                )


def load_deferred_items_ledger(
    body: str | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, dict[str, str]]:
    if body is None:
        if not LEDGER_PATH.is_file():
            raise FileNotFoundError(f"deferred items ledger missing: {LEDGER_PATH}")
        body = LEDGER_PATH.read_text(encoding="utf-8")

    for pattern in FORBIDDEN_SECRET_PATTERNS:
        if pattern.search(body):
            raise ValueError(
                "ledger must never contain secret literals or private keys"
            )

    items = _parse_markdown_table(body, "Deferred and postponed items", ITEM_COLUMNS)
    closures = _parse_markdown_table(
        body, "Closure criteria and evidence", CLOSURE_COLUMNS
    )

    if items.keys() != closures.keys():
        missing_in_closures = sorted(items.keys() - closures.keys())
        missing_in_items = sorted(closures.keys() - items.keys())
        raise ValueError(
            "ID mismatch between ledger tables: "
            f"missing_in_closures={missing_in_closures}, missing_in_items={missing_in_items}"
        )

    resolved_root = repo_root.resolve()
    merged: dict[str, dict[str, str]] = {}
    for item_id, item in items.items():
        closure = closures[item_id]
        record = {**item, **closure}

        if record["Severity"] not in ALLOWED_SEVERITIES:
            raise ValueError(f"{item_id}: invalid severity {record['Severity']!r}")
        if record["Category"] not in ALLOWED_CATEGORIES:
            raise ValueError(f"{item_id}: invalid category {record['Category']!r}")
        if record["Status"] not in ALLOWED_STATUSES:
            raise ValueError(f"{item_id}: invalid status {record['Status']!r}")

        _validate_typed_evidence(
            item_id=item_id,
            evidence=record["Evidence"],
            resolved_root=resolved_root,
        )

        status = record["Status"]
        resolution = record["Resolution"]
        if status == "closed":
            if resolution == "Pending" or not CLOSING_REF_RE.search(resolution):
                raise ValueError(
                    f"{item_id}: closed item must cite a closing PR (#N) or backticked commit SHA in Resolution"
                )
        elif status in ACTIVE_STATUSES:
            if resolution != "Pending":
                raise ValueError(
                    f"{item_id}: active item ({status}) must set Resolution to 'Pending', got {resolution!r}"
                )
        elif status == "wontfix-approved":
            if resolution == "Pending":
                raise ValueError(
                    f"{item_id}: wontfix-approved item must document owner approval rationale in Resolution"
                )

        merged[item_id] = record

    return merged


def test_committed_deferred_items_ledger_is_valid() -> None:
    records = load_deferred_items_ledger()

    expected_ids = {
        "DEF-C1-00",
        "DEF-C1-01",
        "DEF-C1-02",
        "DEF-W1A-01",
        "DEF-W1B-01",
        "DEF-W1D-01",
        "DEF-W1X-01",
        "DEF-W2-1F-01",
        "DEF-W2C-01",
        "DEF-W2D-01",
        "DEF-OPS-01",
    }
    assert len(records) >= len(expected_ids)
    assert expected_ids.issubset(records.keys())
    assert records["DEF-C1-00"]["Status"] == "closed"
    assert records["DEF-W2D-01"]["Status"] == "closed"
    assert records["DEF-W1B-01"]["Status"] == "deferred-upstream"
    assert records["DEF-W2C-01"]["Status"] == "scheduled"


def _minimal_ledger(
    *,
    item_id: str = "DEF-TEST-01",
    severity: str = "medium",
    category: str = "bug-polish",
    status: str = "open",
    summary: str = "Example summary",
    evidence: str = "`repo:README.md`; `pr:#249`",
    resolution: str = "Pending",
    closure_id: str | None = None,
) -> str:
    cid = closure_id or item_id
    return (
        "# Deferred Items Ledger\n\n"
        "## Deferred and postponed items\n\n"
        "| ID | Origin | Severity | Category | Status | Owner | Target | Summary & risk boundary |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        f"| {item_id} | PR #249 | {severity} | {category} | {status} | Maintainer | Phase 3 | {summary} |\n\n"
        "## Closure criteria and evidence\n\n"
        "| ID | Evidence | Done criterion | Resolution |\n"
        "| --- | --- | --- | --- |\n"
        f"| {cid} | {evidence} | Example done criterion | {resolution} |\n"
    )


def test_validator_handles_escaped_pipes_crlf_and_valid_refs(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# test\n", encoding="utf-8")

    # Escaped GFM pipe, CRLF line endings, local: and GHSA/CVE advisories
    ledger = _minimal_ledger(
        summary=r"Handles A \| B cleanly",
        evidence="`repo:README.md`; `local:docs/PLAN.md`; `pr:#249`; `advisory:GHSA-g3hv-75wg-m249`; `advisory:CVE-2026-12345`",
    ).replace("\n", "\r\n")
    parsed = load_deferred_items_ledger(ledger, repo_root=tmp_path)
    assert parsed["DEF-TEST-01"]["Summary & risk boundary"] == "Handles A | B cleanly"

    # Closed item with PR citation or backticked SHA succeeds
    closed_pr = load_deferred_items_ledger(
        _minimal_ledger(status="closed", resolution="Closed in PR #250 (`c119d070`)"),
        repo_root=tmp_path,
    )
    assert closed_pr["DEF-TEST-01"]["Status"] == "closed"

    closed_sha = load_deferred_items_ledger(
        _minimal_ledger(status="closed", resolution="Resolved at `c119d070`"),
        repo_root=tmp_path,
    )
    assert closed_sha["DEF-TEST-01"]["Status"] == "closed"

    # wontfix-approved with explicit rationale succeeds
    wontfix = load_deferred_items_ledger(
        _minimal_ledger(
            status="wontfix-approved",
            resolution="Approved wontfix by owner on 2026-12-31",
        ),
        repo_root=tmp_path,
    )
    assert wontfix["DEF-TEST-01"]["Status"] == "wontfix-approved"


def test_validator_rejects_mismatched_and_invalid_entries(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "README.md").write_text("# test\n", encoding="utf-8")
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("outside secret\n", encoding="utf-8")
    escape_symlink = repo_dir / "escape.md"
    escape_symlink.symlink_to(outside_file)

    # Mismatched table IDs
    with pytest.raises(ValueError, match="ID mismatch"):
        load_deferred_items_ledger(
            _minimal_ledger(closure_id="DEF-TEST-99"), repo_root=repo_dir
        )

    # Duplicate IDs
    dup_body = _minimal_ledger().replace(
        "| DEF-TEST-01 | PR #249 | medium | bug-polish | open | Maintainer | Phase 3 | Example summary |",
        "| DEF-TEST-01 | PR #249 | medium | bug-polish | open | Maintainer | Phase 3 | Example summary |\n"
        "| DEF-TEST-01 | PR #249 | medium | bug-polish | open | Maintainer | Phase 3 | Duplicate row |",
    )
    with pytest.raises(ValueError, match="duplicate deferred item ID"):
        load_deferred_items_ledger(dup_body, repo_root=repo_dir)

    # Invalid ID, severity, category, status
    with pytest.raises(ValueError, match="invalid deferred item ID"):
        load_deferred_items_ledger(
            _minimal_ledger(item_id="BAD-1", closure_id="BAD-1"), repo_root=repo_dir
        )
    with pytest.raises(ValueError, match="invalid severity"):
        load_deferred_items_ledger(
            _minimal_ledger(severity="blocker"), repo_root=repo_dir
        )
    with pytest.raises(ValueError, match="invalid category"):
        load_deferred_items_ledger(_minimal_ledger(category="misc"), repo_root=repo_dir)
    with pytest.raises(ValueError, match="invalid status"):
        load_deferred_items_ledger(
            _minimal_ledger(status="waived-silently"), repo_root=repo_dir
        )

    # Missing heading, duplicate heading, unclosed row, empty cell
    with pytest.raises(ValueError, match="missing or duplicate heading"):
        load_deferred_items_ledger(
            _minimal_ledger().replace("## Deferred and postponed items", "### Wrong"),
            repo_root=repo_dir,
        )
    with pytest.raises(ValueError, match="missing or duplicate heading"):
        load_deferred_items_ledger(
            _minimal_ledger() + "\n## Deferred and postponed items\n",
            repo_root=repo_dir,
        )
    with pytest.raises(ValueError, match="start and end with an unescaped"):
        load_deferred_items_ledger(
            _minimal_ledger().replace("Example summary |", "Example summary"),
            repo_root=repo_dir,
        )
    with pytest.raises(ValueError, match="empty cell"):
        load_deferred_items_ledger(_minimal_ledger(summary="   "), repo_root=repo_dir)

    # Repo reference validation: missing file, traversal, absolute path, symlink escape
    with pytest.raises(ValueError, match="does not exist"):
        load_deferred_items_ledger(
            _minimal_ledger(evidence="`repo:does/not/exist.py`"), repo_root=repo_dir
        )
    with pytest.raises(ValueError, match="unsafe repo reference"):
        load_deferred_items_ledger(
            _minimal_ledger(evidence="`repo:../outside.md`"), repo_root=repo_dir
        )
    with pytest.raises(ValueError, match="unsafe repo reference"):
        load_deferred_items_ledger(
            _minimal_ledger(evidence=f"`repo:{repo_dir / 'README.md'}`"),
            repo_root=repo_dir,
        )
    with pytest.raises(ValueError, match="unsafe repo reference"):
        load_deferred_items_ledger(
            _minimal_ledger(evidence="`repo:escape.md`"), repo_root=repo_dir
        )

    # local:, pr:, advisory:, and missing typed refs validation
    for bad_evidence in (
        "plain text without typed refs",
        "`local:   `",
        "`local:../escape.md`",
        "`local:/abs/path.md`",
        "`pr:249`",
        "`advisory:TBD`",
        "`advisory:   `",
    ):
        with pytest.raises(ValueError):
            load_deferred_items_ledger(
                _minimal_ledger(evidence=bad_evidence), repo_root=repo_dir
            )

    # Closing citation enforcement (reject bare dates, English hex words, and Pending)
    for bad_closed in (
        "Pending",
        "Closed on 20261231",
        "Fixed without citation",
        "acceded",
    ):
        with pytest.raises(ValueError, match="closing PR"):
            load_deferred_items_ledger(
                _minimal_ledger(status="closed", resolution=bad_closed),
                repo_root=repo_dir,
            )

    # Active item with non-Pending resolution; wontfix-approved with Pending
    with pytest.raises(ValueError, match="must set Resolution to 'Pending'"):
        load_deferred_items_ledger(
            _minimal_ledger(status="open", resolution="Fixed in PR #999"),
            repo_root=repo_dir,
        )
    with pytest.raises(ValueError, match="owner approval rationale"):
        load_deferred_items_ledger(
            _minimal_ledger(status="wontfix-approved", resolution="Pending"),
            repo_root=repo_dir,
        )

    # Secret / credentialed URL rejection (synthesized dynamically)
    synthetic_secrets = (
        "ghp_" + "A" * 24,
        "github_pat_" + "B" * 24,
        "sk_live_" + "C" * 20,
        "AKIA" + "1" * 16,
        "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12,
        "postgresql://user:" + "pass123@db.example.com/egp",
        "-----BEGIN " + "PRIVATE KEY-----",
    )
    for fake_secret in synthetic_secrets:
        with pytest.raises(ValueError, match="secret literals"):
            load_deferred_items_ledger(
                _minimal_ledger(summary=f"Leaked {fake_secret}"), repo_root=repo_dir
            )
