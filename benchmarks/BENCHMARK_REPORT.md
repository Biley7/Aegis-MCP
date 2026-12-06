# ARCHER Benchmark Report

## Scope and honesty notice

- Execution backend: `deterministic_test`
- Generated at: 2026-12-06T11:10:52Z
- Results digest (sha256, excludes `generated_at` and `hardware_info`): `86be69a15ed40f0296e8b48fec237eb57663111a1d95e3d6d77e329aecde7b61`
- Synthetic fixtures and modeled costs are not real-world measurements. Modeled cost is an assumption from benchmarks/modeled_assumptions.json, not a Gemini API charge.
- Fixtures are synthetic. Scores measure agreement with the planted Gold_Oracle, not performance on real projects.
- Deterministic-test results verify the harness and the pipeline. They are not a model-quality comparison: every `aegis_*` profile runs the same deterministic pipeline, so their Union Accuracy is equal by construction.
- Cost and latency are modeled assumptions (basis `modeled`). Modeled cost is not a Gemini charge and no network call was made.
- `naive_single_prompt` is a rule-based text reader here, not a language model.

## Profile comparison (aggregate across packages)

| Profile | Status | Union Accuracy | Hallucination rate | Avg cost | Avg latency | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| naive_single_prompt | executed | 29.33% | 0.00% | $0.0000 (modeled) | 800 ms (modeled) | cost_status=zero_local |
| aegis_airgapped_local | executed | 100.00% | 0.00% | $0.0000 (modeled) | 157,500 ms (modeled) | cost_status=zero_local |
| aegis_cloud_frontier | executed | 100.00% | 0.00% | $0.0637 (modeled) | 33,500 ms (modeled) | cost_status=computed |
| aegis_hybrid_pareto | executed | 100.00% | 0.00% | $0.0200 (modeled) | 167,500 ms (modeled) | cost_status=computed |

Aggregate Union Accuracy is the micro average across packages (sum of numerators over sum of denominators). Cost and latency are means across packages. Hallucination rate is invalid citations over citations checked.

## Package 1 results: `package_a_switchgear`

| Profile | Status | Union Accuracy | Hallucination rate | Avg cost | Avg latency | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| naive_single_prompt | executed | 29.27% | 0.00% | $0.0000 (modeled) | 800 ms (modeled) | cost_status=zero_local |
| aegis_airgapped_local | executed | 100.00% | 0.00% | $0.0000 (modeled) | 157,500 ms (modeled) | cost_status=zero_local |
| aegis_cloud_frontier | executed | 100.00% | 0.00% | $0.0637 (modeled) | 33,500 ms (modeled) | cost_status=computed |
| aegis_hybrid_pareto | executed | 100.00% | 0.00% | $0.0200 (modeled) | 167,500 ms (modeled) | cost_status=computed |

### Union Accuracy per dimension

| Profile | compliance | bid | schedule | prequal | governance | Overall (micro) | Overall (macro) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| naive_single_prompt | 27.59% (8/29) | 38.89% (28/72) | 0.00% (0/6) | 0.00% (0/4) | 0.00% (0/12) | 29.27% | 13.30% |
| aegis_airgapped_local | 100.00% (25/25) | 100.00% (72/72) | 100.00% (6/6) | 100.00% (4/4) | 100.00% (12/12) | 100.00% | 100.00% |
| aegis_cloud_frontier | 100.00% (25/25) | 100.00% (72/72) | 100.00% (6/6) | 100.00% (4/4) | 100.00% (12/12) | 100.00% | 100.00% |
| aegis_hybrid_pareto | 100.00% (25/25) | 100.00% (72/72) | 100.00% (6/6) | 100.00% (4/4) | 100.00% (12/12) | 100.00% | 100.00% |

### Pareto-optimal profiles

- Pareto-optimal: `aegis_airgapped_local`, `aegis_cloud_frontier`, `naive_single_prompt`
- `aegis_hybrid_pareto` is dominated by: `aegis_airgapped_local`

## Package 2 results: `package_b_chiller_ood`

| Profile | Status | Union Accuracy | Hallucination rate | Avg cost | Avg latency | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| naive_single_prompt | executed | 29.41% | 0.00% | $0.0000 (modeled) | 800 ms (modeled) | cost_status=zero_local |
| aegis_airgapped_local | executed | 100.00% | 0.00% | $0.0000 (modeled) | 157,500 ms (modeled) | cost_status=zero_local |
| aegis_cloud_frontier | executed | 100.00% | 0.00% | $0.0637 (modeled) | 33,500 ms (modeled) | cost_status=computed |
| aegis_hybrid_pareto | executed | 100.00% | 0.00% | $0.0200 (modeled) | 167,500 ms (modeled) | cost_status=computed |

### Union Accuracy per dimension

| Profile | compliance | bid | schedule | prequal | governance | Overall (micro) | Overall (macro) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| naive_single_prompt | 45.83% (11/24) | 32.56% (14/43) | 0.00% (0/5) | 0.00% (0/3) | 0.00% (0/10) | 29.41% | 15.68% |
| aegis_airgapped_local | 100.00% (21/21) | 100.00% (43/43) | 100.00% (5/5) | 100.00% (3/3) | 100.00% (10/10) | 100.00% | 100.00% |
| aegis_cloud_frontier | 100.00% (21/21) | 100.00% (43/43) | 100.00% (5/5) | 100.00% (3/3) | 100.00% (10/10) | 100.00% | 100.00% |
| aegis_hybrid_pareto | 100.00% (21/21) | 100.00% (43/43) | 100.00% (5/5) | 100.00% (3/3) | 100.00% (10/10) | 100.00% | 100.00% |

### Pareto-optimal profiles

- Pareto-optimal: `aegis_airgapped_local`, `aegis_cloud_frontier`, `naive_single_prompt`
- `aegis_hybrid_pareto` is dominated by: `aegis_airgapped_local`

## Union Accuracy per dimension (aggregate)

| Profile | compliance | bid | schedule | prequal | governance | Overall (micro) | Overall (macro) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| naive_single_prompt | 35.85% (19/53) | 36.52% (42/115) | 0.00% (0/11) | 0.00% (0/7) | 0.00% (0/22) | 29.33% | 14.47% |
| aegis_airgapped_local | 100.00% (46/46) | 100.00% (115/115) | 100.00% (11/11) | 100.00% (7/7) | 100.00% (22/22) | 100.00% | 100.00% |
| aegis_cloud_frontier | 100.00% (46/46) | 100.00% (115/115) | 100.00% (11/11) | 100.00% (7/7) | 100.00% (22/22) | 100.00% | 100.00% |
| aegis_hybrid_pareto | 100.00% (46/46) | 100.00% (115/115) | 100.00% (11/11) | 100.00% (7/7) | 100.00% (22/22) | 100.00% | 100.00% |

## Hallucination rate

| Profile | Rate | Invalid citations | Citations checked | Measurement |
| --- | --- | --- | --- | --- |
| naive_single_prompt | 0.00% | 0 | 0 | not_applicable_deterministic_baseline |
| aegis_airgapped_local | 0.00% | 0 | 261 | validator_service |
| aegis_cloud_frontier | 0.00% | 0 | 261 | validator_service |
| aegis_hybrid_pareto | 0.00% | 0 | 261 | validator_service |

Hallucination counts come from the Validator Service. The naive baseline has no Validator: its rate is reported as 0.0 with a not-applicable measurement tag and its citations are not validated.

## Cost and latency

| Profile | Avg cost | Cost basis | Cost status | Avg latency | Latency basis |
| --- | --- | --- | --- | --- | --- |
| naive_single_prompt | $0.0000 | modeled | zero_local | 800 ms | modeled |
| aegis_airgapped_local | $0.0000 | modeled | zero_local | 157,500 ms | modeled |
| aegis_cloud_frontier | $0.0637 | modeled | computed | 33,500 ms | modeled |
| aegis_hybrid_pareto | $0.0200 | modeled | computed | 167,500 ms | modeled |

Modeled values come from `benchmarks/modeled_assumptions.json`; they are illustrative assumptions, not billing data and not measurements.

## Pareto-optimal profiles (aggregate)

- Pareto-optimal: `aegis_airgapped_local`, `aegis_cloud_frontier`, `naive_single_prompt`
- `aegis_hybrid_pareto` is dominated by: `aegis_airgapped_local`

Dominance maximizes Union Accuracy and minimizes cost and latency. Skipped profiles and profiles on a different backend are not compared.

## Skipped profiles

No profile was skipped.

## Models

| Profile | Models |
| --- | --- |
| naive_single_prompt | inference=deterministic_fixture |
| aegis_airgapped_local | inference=deterministic_fixture |
| aegis_cloud_frontier | inference=deterministic_fixture, modeled_fast=gemini-2.5-flash, modeled_reason=gemini-2.5-pro |
| aegis_hybrid_pareto | inference=deterministic_fixture, modeled_fast=gemini-2.5-flash, modeled_reason=gemini-2.5-pro |

## Hardware

| Field | Value |
| --- | --- |
| cpu_count | 10 |
| machine | arm64 |
| memory_bytes | 17179869184 |
| platform | macOS-27.0.1-arm64-arm-64bit |
| python | 3.12.14 |

## Scoring configuration

- Tolerances: {'usd_abs': 0.01, 'compliance_value_abs': 1e-06}
- Empty-set policy: `vacuous_1.0_excluded_from_micro`
