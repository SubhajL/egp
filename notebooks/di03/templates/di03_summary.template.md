# DI-03 (COL-02): Keyword Exclusion & Opportunity-Loss Audit Summary (Template)

- **Schema version:** `di03.v1`
- **Tool version:** `0.1.0`
- **Inputs processed:** `<N>` DI-01 bundle(s), `<N>` pre-filter search_rows snapshot(s), `<N>` crawl report(s), `<0|1>` human relevance CSV
- **Workload sizing baseline:** `<files>` top-level files/project, `<occurrences>` total occurrences/project, `<MB>` MB/project (`<source>`, n=`<count>`)

> **Custody reminder:** Never commit real historical exports, raw file paths, authenticated URLs, or personal contact fields. Write real DI-03 outputs only to an untracked private directory outside git (e.g., `<private-evidence-dir>/di-03/`).

## 1. Deduplicated Population & Data-Origin Provenance

| Population Segment (`data_origin`) | Unique Canonical Projects | Stage-Eligible | Budget Known | Combined Budget (THB) |
|---|---:|---:|---:|---:|
| `pre_filter_search_row` | `<count>` | `<count>` | `<count>` | `<0.00>` |
| `post_filter_index` | `<count>` | `<count>` | `<count>` | `<0.00>` |
| `downloads_only` | `<count>` | `<count>` | `<count>` | `<0.00>` |
| **Total deduplicated population** | **`<count>`** | **`<count>`** | **`<count>`** | **`<0.00>`** |

## 2. Sample Limits & Decision D-10 Caveats

- `<explicit disclosure of pre-filter keyword breadth, post-filter non-denominator boundaries, and human relevance review coverage>`

## 3. Policy A / B / C / D Comparison

### 3.1 Pre-Filter Stage-Eligible Denominator (`pre_filter_stage_eligible`)

| Policy | Accepted | Excluded | Recovered vs A | Accepted Budget (THB) | Recovered Budget (THB) | Est. Incr. Files / MB | Scoring Flagged |
|---|---:|---:|---:|---:|---:|---:|---:|
| Policy A (Current) | `<count>` | `<count>` | `0` | `<0.00>` | `0.00` | `0.0 / 0.0 MB` | `0` |
| Policy B (IT/Data Maint.) | `<count>` | `<count>` | `<count>` | `<0.00>` | `<0.00>` | `<files / MB>` | `0` |
| Policy C (All Maint. + Score) | `<count>` | `<count>` | `<count>` | `<0.00>` | `<0.00>` | `<files / MB>` | `<count>` |
| Policy D (Profile-Specific) | `<count>` | `<count>` | `<count>` | `<0.00>` | `<0.00>` | `<files / MB>` | `<count>` |

### 3.2 Post-Filter Index Stratum (`post_filter_index` — Non-Denominated Reference)

*(Same Policy A/B/C/D columns, kept strictly separate from pre-filter denominators.)*

## 4. Keyword Effectiveness & Overlap

| Keyword | Profiles | Unique | Pre-Filter | Post-Filter | Stage-Elig. | Pol. A Acc. | Pol. A Excl. | Pol. D Acc. | Pol. A Excl. Budget (THB) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `<keyword>` | `<tor/toe/lue>` | `<count>` | `<count>` | `<count>` | `<count>` | `<count>` | `<count>` | `<count>` | `<0.00>` |

## 5. Procurement-Method Breakdown

| Method | Unique | Pre-Filter | Stage-Elig. | Pol. A Acc. | Pol. A Excl. | Pol. D Acc. | Total Budget (THB) | Pol. A Excl. Budget (THB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `<method>` | `<count>` | `<count>` | `<count>` | `<count>` | `<count>` | `<count>` | `<0.00>` | `<0.00>` |

## 6. Budget-Band Distribution

| Budget Band | Unique | Evaluable | Total Budget (THB) | Pol. A Acc. | Pol. A Excl. | Pol. B Rec. | Pol. C Rec. | Pol. D Rec. |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `<band>` | `<count>` | `<count>` | `<0.00>` | `<count>` | `<count>` | `<count>` | `<count>` | `<count>` |

## 7. Top Agencies & Human Relevance Review Sheet (`di03_relevance_review.csv`)

- Review sheet rows exported: `<count>`
- Human labels applied (`yes` / `no` / `unsure`): `<count>`
- Sanitization gate report: all redaction counters reported and fail-closed verified via `verify_no_leaks`.
