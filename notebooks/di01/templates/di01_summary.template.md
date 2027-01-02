# DI-01 Sanitized Historical Procurement Inventory Summary (Template)

- **Schema version:** `di01.v1`
- **Tool version:** `0.1.0`
- **Inputs processed:** `<N>` crawl report(s), `<N>` Excel index file(s), `<N>` download folder(s)

> **Custody reminder:** Never commit real historical exports, raw file paths, authenticated URLs, or personal contact fields. Write real outputs only to an untracked private directory outside git (e.g., `<private-evidence-dir>/di-01/`).

## 1. Overview Metrics

| Metric | Value |
|---|---:|
| Unique canonical projects | `<count>` |
| Stage-eligible projects | `<count>` |
| Excluded by configured rules | `<count>` |
| Total artifact occurrences (incl. nested members) | `<count>` |
| Valid artifact occurrences | `<count>` |
| Invalid / limit-exceeded occurrences | `<count>` |
| Unique SHA-256 content hashes | `<count>` |
| Duplicate occurrences | `<count>` |
| Duplicate ratio (`duplicates / hashed`) | `<0.0000 (0.00%)>` |
| Label-only vs. context classification conflicts | `<count>` |

## 2. Counts by Failure Category

| Failure Category | Project Count | Representative Canonical IDs |
|---|---:|---|
| `<failure_tag>` | `<count>` | `<canonical_id_1>, <canonical_id_2>` |

## 3. Counts by File Type & Validation Outcome

| File Type / Bucket | Occurrence Count |
|---|---:|
| `<validated_format_or_invalid_ext>` | `<count>` |

### Invalid / Limit-Exceeded Validation Reasons

| Validation Reason | Occurrence Count |
|---|---:|
| `<validation_reason>` | `<count>` |

## 4. Stage Eligibility & Configured Exclusion Outcomes

| Stage Eligibility Outcome | Project Count |
|---|---:|
| `<eligible_invitation / eligible_pre_award / ineligible_prelim_pricing / ineligible_post_award_or_other / unknown>` | `<count>` |

| Matched Exclusion Rule | Project Count | Combined Budget (THB) |
|---|---:|---:|
| `<rule>` | `<count>` | `<0.00>` |

## 5. Context-Aware Classification Distribution

| `document_type+document_phase` | Occurrence Count |
|---|---:|
| `<document_type+document_phase>` | `<count>` |

## 6. Deduplication Highlights

| SHA-256 (prefix) | Format | Size (bytes) | Occurrences | Unique Projects |
|---|---|---:|---:|---:|
| `<sha256[:12]>` | `<format>` | `<bytes>` | `<count>` | `<projects>` |

## 7. Sanitization Gate Report

| Redaction Category | Count |
|---|---:|
| `auth_headers_redacted` | `<count>` |
| `contact_fields_redacted` | `<count>` |
| `emails_redacted` | `<count>` |
| `home_paths_redacted` | `<count>` |
| `national_ids_redacted` | `<count>` |
| `phones_redacted` | `<count>` |
| `secret_tokens_redacted` | `<count>` |
| `sensitive_keys_redacted` | `<count>` |
| `url_tokens_stripped` | `<count>` |
