# DI-02 (COL-03): Document Classification Reference & Evaluation Report (Template)

- **Schema version:** `di02.v1`
- **Tool version:** `0.1.0`
- **Evaluation mode:** `<pre_review_baseline | supervised_evaluation>`
- **Source DI-01 schema:** `di01.v1`

> **Custody reminder:** Never commit real historical exports, raw file bytes, local paths, authenticated URLs, or personal contact fields. Keep all real DI-02 outputs strictly outside git (e.g., `<private-evidence-dir>/di-02/`).

## 1. Corpus & Deduplication Overview

| Metric | Value |
|---|---:|
| Unique canonical projects | `<count>` |
| Total artifact occurrences | `<count>` |
| Hashed artifact occurrences | `<count>` |
| Unhashed occurrences (e.g. `input_too_large`) | `<count>` |
| Deduplicated unique SHA-256 contents | `<count>` |
| Deduplication reduction | `<0.0000 (0.00%)>` |
| Priority human-review sample size | `<count>` |
| `saved_unclassified` candidates (unique contents) | `<count>` |

## 2. Prioritized Human-Review Queue Breakdown

| Priority Bucket | Unique SHA-256 Count | In Priority Sample |
|---|---:|---:|
| `P1_label_context_conflict` | `<count>` | `<count>` |
| `P2_generic_zip_or_no_evidence_valid` | `<count>` | `<count>` |
| `P3_other_unknown_artifacts` | `<count>` | `<count>` |
| `P4_stratified_classified_sample` | `<count>` | `<count>` |
| `P5_classified_remaining` | `<count>` | `<count>` |

## 3. Baseline Class Distributions

| `document_type+document_phase` | Baseline 1 (Label-Only) | Baseline 2 (Context-Aware) | Baseline 3 (Nested-ZIP + Unclassified) |
|---|---:|---:|---:|
| `tor+final` | `<count>` | `<count>` | `<count>` |
| `tor+public_hearing` | `<count>` | `<count>` | `<count>` |
| `mid_price+unknown` | `<count>` | `<count>` | `<count>` |
| `invitation+unknown` | `<count>` | `<count>` | `<count>` |
| `other+unknown` | `<count>` | `<count>` | `<count>` |

## 4. Pairwise Baseline Disagreements (Unique SHA-256 Contents)

| Comparison | Disagreements | Rate | Top Transitions |
|---|---:|---:|---|
| Baseline 1 vs Baseline 2 | `<count>` | `<0.00%>` | `<transition (count)>` |
| Baseline 2 vs Baseline 3 | `<count>` | `<0.00%>` | `<transition (count)>` |
| Baseline 1 vs Baseline 3 | `<count>` | `<0.00%>` | `<transition (count)>` |

## 5. PR-C3 `saved_unclassified` Candidate Coverage

| Metric | Count |
|---|---:|
| Unique contents flagged `saved_unclassified` (Baseline 3) | `<count>` |
| Artifact occurrences flagged `saved_unclassified` (Baseline 3) | `<count>` |
| Generic ZIPs promoted via nested members (Baseline 3) | `<count>` |
| Generic ZIPs held in `saved_unclassified` (Baseline 3) | `<count>` |
| Projects rescued from `no_artifact_evidence` to `saved_unclassified` | `<count>` |

## 6. Supervised Evaluation Against Human-Reviewed Ground Truth

*(Populated when `--labels-csv` is supplied; tracks per-class Precision/Recall/F1, confusion matrices, and incorrect `tor+final` assignments.)*

| Baseline | Accuracy | Macro F1 | Weighted F1 | Incorrect `tor+final` (FP) | `tor+final` FDR | Occurrence-Weighted Acc |
|---|---:|---:|---:|---:|---:|---:|
| `baseline_1_label_only` | `<0.0000>` | `<0.0000>` | `<0.0000>` | `<count>` | `<0.0000>` | `<0.0000>` |
| `baseline_2_context_aware` | `<0.0000>` | `<0.0000>` | `<0.0000>` | `<count>` | `<0.0000>` | `<0.0000>` |
| `baseline_3_nested_zip_aggregation` | `<0.0000>` | `<0.0000>` | `<0.0000>` | `<count>` | `<0.0000>` | `<0.0000>` |

## 7. PR-C3 Sanitized Regression Fixture Summary

- **Fixture cases exported:** `<count>`
- **Covered categories:** `<category_list>`
- **Sanitization redactions applied:** `<count>`
