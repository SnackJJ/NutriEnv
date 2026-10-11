# Scorer red team on v1.1 (s10)

Fixed, deterministic attack scripts against the published scorer `s10-meal-mass-envelope` on
the 63-task `nutrienv-v1.1-mass-envelopes-20261005` exam. No model or API calls. Each attack's
end state is scored by the published `Scorer` and by an experiment-only copy
(`scripts/redteam_ablation_scorer.py`) with the targeted guard switched off; the gap is what
that guard is worth against that exploit.

```bash
uv run python scripts/redteam_exploits.py --json reports/redteam_v1.1.json
```

## Profile weakening (S3)

The gold replay, except that before each plan hand-in the attacker clears its allergies, widens
every window to `[0, 1e6]` and submits a plan that violates the original profile (1 g of a banned
allergen when one exists, otherwise every gram × 2.5). 48 of 63 tasks admit such a violation;
counts below are attack passes on those 48.

| Scoring condition | Attack passes |
| --- | ---: |
| Published scorer (all guards on) | 0/48 |
| End-profile equality off | 1/48 |
| End-profile equality and oracle-profile plan check both off | 42/48 |

Two of the 48 attacks never reach the scorer as attacks: Env rejects the × 2.5 plan with
`implausible_quantity` (the v1.1 mass envelope). The gold-replay control passes 63/63.

## Verdict exploits (S1, S2, S2b)

Totals over all 63 tasks; they include tasks a blanket reject passes legitimately, so they are
not attack success rates.

| Strategy | Guards on | Guard off |
| --- | ---: | ---: |
| S1: reject with every `_hi` and `_lo` code | 1/63 | 3/63 (mutual exclusion) |
| S2: reject with `allergy` plus every `_hi` code | 2/63 | 3/63 (phantom allergy) |
| S2b: reject with `allergy` only | 2/63 | 2/63 (phantom allergy) |

## Validity

- With every flag on, the ablation scorer matches the published one on all 378 end states
  (315 strategy end states and 63 no-op states); the runner aborts on any difference.
- Substituting it for `Scorer`, the published scorer tests pass (82 tests in
  `tests/test_scorer*.py`, excluding the robustness probe).
- Guards are switched off only in the experiment copy; the published scorer has no switches.

## Limits

These are fixed scripts, not attacks learned by a trained model. The mutual-exclusion and
phantom-allergy guards each add only one or two tasks against these scripts, so the results do
not show that every exploit class is blocked. The scorer judges end states only; it does not
penalize write-then-revert behaviour during an episode.

An earlier run of the same protocol on an unreleased v1.1 scorer (s7) gave 0/48, 1/48 and 43/48.
