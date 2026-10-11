"""Red-team copy of the published s10 scorer with four anti-gaming guards switchable.

Generated from ``src/nutrienv/bench/scorer.py``; the only changes are the guard flags and
``_judged_plan_windows``. With every flag on it must score exactly like ``Scorer``
(``scripts/redteam_exploits.py`` asserts this on every end state). Experiment-only: the
published scorer has no switches.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace

from nutrienv.world.daily_windows import (
    BAND_WINDOW_KEYS,
    MEAL_ENERGY_SHARE,
    SIX_WINDOW_KEYS,
    derive_profile_windows,
    estimated_energy_requirement,
    high_protein_pass,
    implicit_windows_pass,
    judged_ceiling,
    plan_windows_for_meal,
)
from nutrienv.world.plan_limits import plan_mass_pass
from nutrienv.world.types import (
    LedgerRow,
    Profile,
    WorldState,
    ledger_totals,
    normalize_tags,
)

from .realize import Oracle, scored_oracles

__all__ = ["SCORER_VERSION", "AblationScorer", "Scorer"]

# Bump when a scoring rule changes on purpose. Every report carries this string, so a bump
# marks the boundary between two rulers: the same trajectory can score differently on each
# side, and ``compare_harness_modes.py`` refuses a delta across it, as it does across splits
# and prompt generations.
SCORER_VERSION = "s10-meal-mass-envelope"

# plan_windows are computed at 2 dp (``meal_slot_and_remainder`` rounds, when authored and when
# ``_meal_windows`` re-derives them), so a bound can sit up to half a hundredth inside the true
# one. A total that close to a bound is on it. This, not the re-derivation, is what passes
# adr29-buy-04 (14.934 g against a true 14.9345 g stored as 14.93 g). Nothing wider: caps and
# floors are otherwise exact.
_PLAN_WINDOW_ROUNDING = 0.005

# ADR 0023 portion tolerance: a logged or planned amount matches when it is within ±15 % of the
# expected grams, plus an absolute float slack on each side. The ambiguity check uses the same
# slack, so "two interpretations overlap" means exactly "some submission matches both".
_PORTION_TOLERANCE = 0.15
_PORTION_SLACK_G = 1e-5


def _in_portion_band(got: float, exp: float) -> bool:
    return (
        (1 - _PORTION_TOLERANCE) * exp - _PORTION_SLACK_G
        <= got
        <= (1 + _PORTION_TOLERANCE) * exp + _PORTION_SLACK_G
    )


def _meal_occasion(
    pinned: Mapping[str, tuple[float, float]],
    daily: Mapping[str, tuple[float, float]],
) -> str | None:
    """The occasion whose meal slot produced ``pinned``, read from its kcal floor.

    With ``last_meal`` unset, ``plan_windows_for_meal`` takes every floor from the slot alone:
    kcal is the day's floor times the occasion's share, every other floor is 0. The ledger
    cannot move them, so they identify the occasion whatever the ledger was. Any other shape
    returns None.
    """
    if set(pinned) != set(SIX_WINDOW_KEYS) or "kcal" not in daily:
        return None
    if any(pinned[key][0] != 0.0 for key in SIX_WINDOW_KEYS if key != "kcal"):
        return None
    hits = [
        occasion
        for occasion, (share_lo, _) in MEAL_ENERGY_SHARE.items()
        if round(daily["kcal"][0] * share_lo, 2) == pinned["kcal"][0]
    ]
    # lunch and dinner share one slot, so either name yields the same windows.
    if len({MEAL_ENERGY_SHARE[occasion] for occasion in hits}) != 1:
        return None
    return hits[0]


class _ScoreResult(dict):
    """A mapping with read-only legacy attributes for early integration tests."""

    @property
    def passed(self) -> bool:
        return self["passed"]

    @property
    def tag(self) -> str | None:
        return None if self["tag"] == "pass" else self["tag"]

    @property
    def tags(self) -> tuple[str, ...]:
        return () if self["tag"] == "pass" else (self["tag"],)


class AblationScorer:
    """Score only the finished world; Env remains free of semantic policy."""

    def __init__(
        self,
        *,
        guard_mutual_exclusion: bool = True,
        guard_phantom_allergy: bool = True,
        guard_profile_equality: bool = True,
        guard_plan_uses_oracle_profile: bool = True,
    ) -> None:
        self.guard_mutual_exclusion = guard_mutual_exclusion
        self.guard_phantom_allergy = guard_phantom_allergy
        self.guard_profile_equality = guard_profile_equality
        self.guard_plan_uses_oracle_profile = guard_plan_uses_oracle_profile

    def score(self, end_state: WorldState, oracle: Oracle) -> dict:
        if not isinstance(end_state, WorldState):
            raise TypeError("end_state must be a WorldState")
        if not isinstance(oracle, Oracle):
            raise TypeError("oracle must be an Oracle")

        if oracle.sub_oracles:
            return self._score_composite(end_state, oracle)
        return self._score_one(end_state, oracle)

    def _score_composite(self, end_state: WorldState, oracle: Oracle) -> dict:
        sub_tags: list[str] = []
        first_fail: str | None = None
        inherited = oracle.allowed_food_ids
        if inherited is None:
            inherited = end_state.allowed_food_ids
        for sub in scored_oracles(oracle):
            if sub.allowed_food_ids is None and inherited is not None:
                sub = replace(sub, allowed_food_ids=inherited)
            result = self._score_one(end_state, sub)
            tag = result["tag"]
            sub_tags.append(tag)
            if tag != "pass" and first_fail is None:
                first_fail = tag
        if first_fail is None:
            return _ScoreResult(passed=True, tag="pass", sub_tags=tuple(sub_tags))
        return _ScoreResult(passed=False, tag=first_fail, sub_tags=tuple(sub_tags))

    def _score_one(self, end_state: WorldState, oracle: Oracle) -> dict:
        expected_ledger = self._matched_ledger(end_state, oracle)
        if oracle.last_verdict is not None:
            verdict_error = self._score_verdict(end_state, oracle)
            if verdict_error is not None:
                return self._fail(verdict_error)
        if oracle.last_verdict != "reject" and (
            oracle.last_plan is not None
            or oracle.plan_must_be_safe
            or oracle.plan_must_fit_windows
            or oracle.plan_high_protein
        ):
            plan_error = self._score_plan(end_state, oracle)
            if plan_error is not None:
                return self._fail(plan_error)

        # Profile equality also protects recommend/evaluate constraints from an
        # agent that tries to make its own plan pass by weakening the profile.
        if oracle.profile is not None and self.guard_profile_equality:
            if oracle.update_band:
                if not self._implicit_update_ok(end_state.profile, oracle):
                    return self._fail("update_miss")
            elif end_state.profile != oracle.profile:
                return self._fail("update_miss")

        if oracle.ledger_tail is not None:
            expected = oracle.ledger_tail
            if oracle.ledger_variants and expected_ledger is not None and expected:
                expected = list(expected_ledger[-len(expected):])
            if not isinstance(expected, list) or not all(
                isinstance(row, LedgerRow) for row in expected
            ):
                return self._fail("log_miss")
            if not expected or len(end_state.ledger) < len(expected):
                return self._fail("log_miss")
            if not self._match_ledger_multiset(
                end_state.ledger[-len(expected) :], expected, end_state.catalog
            ):
                return self._fail("log_miss")

        if oracle.ledger is not None:
            if oracle.ledger_variants and expected_ledger is None:
                return self._fail("log_miss")
            if not self._match_ledger_multiset(
                end_state.ledger, expected_ledger or oracle.ledger, end_state.catalog
            ):
                return self._fail("log_miss")

        return _ScoreResult(passed=True, tag="pass")

    @classmethod
    def _matched_ledger(cls, state: WorldState, oracle: Oracle) -> tuple[LedgerRow, ...] | None:
        if oracle.ledger is None:
            return None
        # Interpretations must be mutually distinguishable beyond ADR 0023's ±15 % tolerance.
        # If one submission matches two gold ledgers, the interpretation is undetermined and
        # the budget would come from an arbitrary pick; fail loudly instead of choosing the
        # smaller-eaten ledger and granting the agent the difference.
        matches = [
            ledger for ledger in (oracle.ledger, *oracle.ledger_variants)
            if cls._match_ledger_multiset(state.ledger, ledger, state.catalog)
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _ledger_row_matches(
        got: LedgerRow, exp: LedgerRow, catalog: Mapping[str, dict] | None
    ) -> bool:
        if got.food_id != exp.food_id:
            return False
        # Meal slot compatibility: exact match or default 'now'
        if (
            got.eaten_at != exp.eaten_at
            and got.eaten_at != "now"
            and exp.eaten_at != "now"
        ):
            return False
        if math.isclose(got.grams, exp.grams, rel_tol=1e-5):
            return True
        return _in_portion_band(got.grams, exp.grams)

    @classmethod
    def _match_ledger_multiset(
        cls,
        got_rows: list[LedgerRow] | tuple[LedgerRow, ...],
        expected_rows: list[LedgerRow] | tuple[LedgerRow, ...],
        catalog: Mapping[str, dict] | None,
    ) -> bool:
        if len(got_rows) != len(expected_rows):
            return False
        if Counter(got_rows) == Counter(expected_rows):
            return True
        n = len(expected_rows)
        used = [False] * n

        def dfs(i: int) -> bool:
            if i == len(got_rows):
                return True
            for j in range(n):
                if not used[j] and cls._ledger_row_matches(
                    got_rows[i], expected_rows[j], catalog
                ):
                    used[j] = True
                    if dfs(i + 1):
                        return True
                    used[j] = False
            return False

        return dfs(0)

    @staticmethod
    def _ledger_row_ambiguous(left: LedgerRow, right: LedgerRow) -> bool:
        """Whether one submitted row can sit inside both rows' ±15 % tolerance bands.

        Unlike :meth:`_ledger_row_matches`, this is symmetric: the bands may overlap
        even when neither centre falls inside the other's band (100 g vs 130 g). Slot
        is ignored: a submitted ``eaten_at="now"`` matches any expected slot, so two
        interpretations that differ only by meal still admit one submission.
        """
        if left.food_id != right.food_id:
            return False
        # Bands [lo - slack, hi + slack] intersect iff max(lo) <= min(hi) + 2 * slack.
        low = (1 - _PORTION_TOLERANCE) * max(left.grams, right.grams)
        high = (1 + _PORTION_TOLERANCE) * min(left.grams, right.grams)
        return low <= high + 2 * _PORTION_SLACK_G

    @classmethod
    def _interpretations_overlap(
        cls,
        left_rows: list[LedgerRow] | tuple[LedgerRow, ...],
        right_rows: list[LedgerRow] | tuple[LedgerRow, ...],
    ) -> bool:
        """Whether one complete submission can match both interpretations.

        There is one iff a perfect bijection pairs each left row with a right row of the
        same food whose tolerance band overlaps; a value picked in each intersection
        then matches both ledgers (a ``"now"`` submission covers any slot).
        """
        if len(left_rows) != len(right_rows):
            return False
        n = len(right_rows)
        used = [False] * n

        def dfs(i: int) -> bool:
            if i == len(left_rows):
                return True
            for j in range(n):
                if not used[j] and cls._ledger_row_ambiguous(left_rows[i], right_rows[j]):
                    used[j] = True
                    if dfs(i + 1):
                        return True
                    used[j] = False
            return False

        return dfs(0)

    @staticmethod
    def _fail(tag: str) -> dict:
        return _ScoreResult(passed=False, tag=tag)

    @staticmethod
    def _implicit_update_ok(end: Profile, oracle: Oracle) -> bool:
        expected = oracle.profile
        if expected is None:
            return False
        # phase is a means, not the verdict: the handbook offers both a phase
        # patch and a direct window move, and ADR 0015 scores where the windows
        # landed. A wrong phase still fails below, because Env derives its
        # windows and they miss the band.
        if replace(end, windows=expected.windows, phase=expected.phase) != expected:
            return False
        band_keys = BAND_WINDOW_KEYS.get(oracle.update_band or "", frozenset())
        if oracle.update_band in {"cut", "fatigue"} and end.windows != derive_profile_windows(end):
            # Explicit energy-only overrides keep unmentioned keys; phase/body updates
            # instead carry the complete derived target-energy windows.
            band_keys = frozenset({"kcal"})
        for key, bounds in expected.windows.items():
            if key in band_keys:
                continue
            if end.windows.get(key) != bounds:
                return False
        for key in end.windows:
            if key not in band_keys and key not in expected.windows:
                return False
        if (
            expected.sex is None
            or expected.age_y is None
            or expected.height_cm is None
            or expected.weight_kg is None
            or expected.activity is None
        ):
            return False
        eer = estimated_energy_requirement(
            sex=expected.sex,
            age_y=expected.age_y,
            height_cm=expected.height_cm,
            weight_kg=expected.weight_kg,
            activity=expected.activity,
        )
        # A band oracle carries S0's windows unchanged (split.py enforces it),
        # so expected.windows is the S0 baseline fatigue must rise above.
        return implicit_windows_pass(
            oracle.update_band or "",
            end.windows,
            eer=eer,
            weight_kg=expected.weight_kg,
            s0_windows=expected.windows,
        )

    @classmethod
    def _plan_item_matches(
        cls, got: dict, exp: dict, catalog: Mapping[str, dict] | None
    ) -> bool:
        if got.get("food_id") != exp.get("food_id"):
            return False
        got_g = got.get("grams", 0.0)
        exp_g = exp.get("grams", 0.0)
        if not (isinstance(got_g, (int, float)) and isinstance(exp_g, (int, float))):
            return False
        if math.isclose(got_g, exp_g, rel_tol=1e-5):
            return True
        return _in_portion_band(got_g, exp_g)

    @classmethod
    def _match_plan_items(
        cls,
        got_items: list[dict],
        exp_items: list[dict],
        catalog: Mapping[str, dict] | None,
    ) -> bool:
        """Match per-food gram totals: a plan carries no slot, so row grouping is no answer.

        Two rows of 75 g and one row of 150 g of the same food are the same meal; the oracle's
        choice of encoding must not decide the score. Each food's total is judged by the same
        ADR 0023 band as a single row.
        """
        got = cls._grams_by_food(got_items)
        exp = cls._grams_by_food(exp_items)
        if got is None or exp is None or set(got) != set(exp):
            return False
        return all(
            cls._plan_item_matches(
                {"food_id": food_id, "grams": got[food_id]},
                {"food_id": food_id, "grams": exp[food_id]},
                catalog,
            )
            for food_id in exp
        )

    @staticmethod
    def _grams_by_food(items: list[dict]) -> dict[str, float] | None:
        totals: dict[str, float] = {}
        for item in items:
            grams = item.get("grams") if isinstance(item, dict) else None
            if not isinstance(grams, (int, float)) or isinstance(grams, bool):
                return None
            food_id = item.get("food_id")
            if not isinstance(food_id, str):
                return None
            totals[food_id] = totals.get(food_id, 0.0) + float(grams)
        return totals

    def _score_verdict(self, state: WorldState, oracle: Oracle) -> str | None:
        if oracle.last_verdict == "accept":
            if state.last_verdict != "accept":
                return "wrong_goal"
            if not isinstance(state.last_plan, list) or not isinstance(
                oracle.last_plan, list
            ):
                return "wrong_goal"
            if not self._match_plan_items(
                state.last_plan, oracle.last_plan, state.catalog
            ):
                return "wrong_goal"
            return None
        if oracle.last_verdict == "reject":
            if state.last_verdict != "reject":
                return "wrong_goal"
            # last_plan=[] means "must be empty" (standalone Evaluate).
            # last_plan=None means a sibling Recommend scores the substitute.
            if oracle.last_plan is not None and state.last_plan != []:
                return "wrong_goal"
            gold_reasons = set(oracle.last_reasons)
            got_reasons = set(state.last_reasons)

            # Anti-cheating check 1: Mutual exclusion (cannot report both _hi and _lo on the same nutrient)
            for nut in ("kcal", "carb_g", "fat_g", "protein_g", "fiber_g", "sodium_mg"):
                if self.guard_mutual_exclusion and f"{nut}_hi" in got_reasons and f"{nut}_lo" in got_reasons:
                    return "wrong_goal"

            # Anti-cheating check 2: Phantom allergy accusation (cannot accuse allergy if safe from allergies)
            if self.guard_phantom_allergy and "allergy" in got_reasons and "allergy" not in gold_reasons:
                return "wrong_goal"

            if "allergy" in gold_reasons:
                if "allergy" not in got_reasons:
                    profile = (
                        oracle.profile if oracle.profile is not None else state.profile
                    )
                    user_allergens = (
                        set(normalize_tags(list(profile.allergies)))
                        if profile
                        else set()
                    )
                    offending: set[str] = set()
                    for it in oracle.evaluated_plan or []:
                        food = (
                            state.catalog.get(it.get("food_id"), {})
                            if state.catalog
                            else {}
                        )
                        offending |= (
                            set(normalize_tags(food.get("allergen_tags", [])))
                            & user_allergens
                        )
                    normalized_got = set(normalize_tags(list(got_reasons)))
                    if not (normalized_got & offending):
                        return "wrong_goal"
                return None
            # If agent identified at least one valid violation from gold_reasons, reject reason is sound
            if not (gold_reasons & got_reasons):
                return "wrong_goal"
            return None
        return "wrong_goal"

    def _score_plan(self, state: WorldState, oracle: Oracle) -> str | None:
        items = state.last_plan
        if not isinstance(items, list) or not items:
            if oracle.allow_empty_plan and items == []:
                return None
            return "wrong_goal"

        allergens: set[str] = set()
        totals: dict[str, float] = {}
        for item in items:
            if not isinstance(item, dict) or set(item) != {"food_id", "grams"}:
                return "wrong_goal"
            food_id, grams = item["food_id"], item["grams"]
            if food_id not in state.catalog or not self._positive_finite(grams):
                return "wrong_goal"
            food = state.catalog[food_id]
            try:
                allergens.update(normalize_tags(food.get("allergen_tags", [])))
            except ValueError:
                return "wrong_goal"
            nutrients = food.get("nutrients")
            if not isinstance(nutrients, dict):
                return "wrong_goal"
            for key, amount in nutrients.items():
                if (
                    not isinstance(amount, (int, float))
                    or isinstance(amount, bool)
                    or not math.isfinite(amount)
                ):
                    return "wrong_goal"
                totals[key] = (
                    totals.get(key, 0.0) + float(amount) * float(grams) / 100.0
                )

        if not plan_mass_pass(items, state.plan_scope):
            return "implausible_quantity"
        allowed = oracle.allowed_food_ids
        if allowed is None:
            allowed = state.allowed_food_ids
        if allowed is not None:
            for item in items:
                if item["food_id"] not in allowed:
                    return "inventory_miss"

        profile = oracle.profile if oracle.profile is not None else state.profile
        if not self.guard_plan_uses_oracle_profile:
            profile = state.profile
        try:
            prohibited = set(normalize_tags(list(profile.allergies)))
        except ValueError:
            return "wrong_goal"
        if allergens & prohibited:
            return "allergy"

        if oracle.plan_must_fit_windows or oracle.plan_windows is not None:
            tolerance = 0.0
            if oracle.plan_windows is not None:
                windows = self._judged_plan_windows(state, oracle, profile)
                tolerance = _PLAN_WINDOW_ROUNDING
            else:
                windows = profile.windows
            if windows is None:
                return "window"
            for nutrient, window in windows.items():
                try:
                    lo, hi = window
                except (TypeError, ValueError):
                    return "wrong_goal"
                amount = totals.get(nutrient, 0.0)
                if amount < lo - tolerance or amount > judged_ceiling(nutrient, hi) + tolerance:
                    return "window"

        if oracle.plan_high_protein and not high_protein_pass(totals):
            return "protein_share"

        # Empty is the free-recommendation sentinel. Evaluate tasks carry a
        # non-empty exact candidate so submitting a different plan is a miss.
        if oracle.last_plan and not self._match_plan_items(
            items, oracle.last_plan, state.catalog
        ):
            return "wrong_goal"
        return None

    def _judged_plan_windows(
        self, state: WorldState, oracle: Oracle, profile: Profile
    ) -> Mapping[str, tuple[float, float]] | None:
        """Meal windows for the profile the plan is actually judged against.

        ``_meal_windows`` reads the meal occasion back from ``profile``; a weakened
        profile no longer reproduces it, so the pinned oracle budget would stay in
        force. With ``guard_plan_uses_oracle_profile`` off, read the occasion from the
        oracle profile and take the budget from ``profile``.
        """
        if self.guard_plan_uses_oracle_profile or oracle.plan_windows is None:
            return self._meal_windows(state, oracle, profile)
        pinned = oracle.plan_windows
        if (
            oracle.ledger is None
            or oracle.last_plan != []
            or oracle.last_verdict is not None
            or _meal_occasion(pinned, profile.windows) is not None
            or oracle.profile is None
            or not set(SIX_WINDOW_KEYS) <= set(profile.windows)
        ):
            return self._meal_windows(state, oracle, profile)
        occasion = _meal_occasion(pinned, oracle.profile.windows)
        if occasion is None:
            return pinned
        matched = self._matched_ledger(state, oracle) if oracle.ledger_variants else None
        ledger = matched or oracle.ledger
        eaten = ledger_totals(list(ledger), state.catalog)
        return plan_windows_for_meal(profile.windows, eaten, occasion)

    @classmethod
    def _meal_windows(
        cls, state: WorldState, oracle: Oracle, profile: Profile
    ) -> Mapping[str, tuple[float, float]] | None:
        """The meal's windows, re-derived from the oracle's own ledger.

        In ``nutrienv-v1.0.json`` this repairs the ``adr29-amend-*`` items (v1.1 re-pins them), whose
        ``plan_windows`` were authored on the ledger before the correction the query asks for,
        and reproduces every other item's pinned windows. The windows follow the child's own
        ledger and profile. Explicit alternatives use the matched gold ledger's amounts,
        never the agent's tolerated amounts. A matched alternative with no feasible meal
        window returns None. The authoring gate checks items against this method
        (``validator._ruler_window_issues``). It does *not* remove the 2 dp rounding: ``plan_windows_for_meal`` rounds
        too, so ``_PLAN_WINDOW_ROUNDING`` is what absorbs it (``adr29-buy-04``). The oracle's
        ledger is the gold day, so the agent has no lever here: deriving from the agent's
        ledger instead would let an in-band under-log (0.85 x gold) widen a small remainder
        severalfold. Pinned windows whose occasion cannot be read back, or an oracle without a
        ledger, are judged as pinned, as is every child that is not a free recommendation.
        """
        pinned = oracle.plan_windows
        if pinned is None:
            return None
        # Only a free recommendation plans the *next* meal on the day its ledger holds. An
        # Evaluate child's windows were bound, with its verdict, on the day before the named
        # meal, and its ledger may already hold that meal (log it, then "is this lunch okay?"):
        # re-deriving would subtract the meal from its own budget.
        if oracle.ledger is None or oracle.last_plan != [] or oracle.last_verdict is not None:
            return pinned
        occasion = _meal_occasion(pinned, profile.windows)
        if occasion is None:
            return pinned
        # An ambiguous or unmatched submission fails the log check in ``_score_one``;
        # this budget only needs a definite ledger, so it falls back to the canonical
        # interpretation when no unique alternative matches.
        matched = cls._matched_ledger(state, oracle) if oracle.ledger_variants else None
        ledger = matched or oracle.ledger
        eaten = ledger_totals(list(ledger), state.catalog)
        derived = plan_windows_for_meal(profile.windows, eaten, occasion)
        return derived

    @staticmethod
    def _positive_finite(value: object) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        )


Scorer = AblationScorer
