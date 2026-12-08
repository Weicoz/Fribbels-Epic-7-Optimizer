"""Property-based testing suite with deterministic RNG and minimal counterexample shrinking.

Zero external dependencies (pure Python 3.10+ stdlib + unittest).
Codifies all historical bug fixes in Fribbels-Epic-7-Optimizer local_mcp into
non-regressing invariants (P1-P14) plus a self-test of the shrinking engine (P0).

Run:
    python -m unittest tests_mcp.test_properties -v
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import random
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

from local_mcp.augmenter import (
    ORIGIN_LV78_MAIN_SIGNATURES,
    STAT_TYPES,
    augment_item,
    is_gaveleets,
    resolve_effective_level,
)
from local_mcp.config import ROOT_DIR, RuntimeConfig
from local_mcp.evaluator import (
    FLAT_STATS,
    build_account_profile,
    calc_gs,
    estimate_ingame_es,
    estimate_reforged_lv90,
    evaluate_enhance_and_reforge,
    evaluate_piece,
    is_locked,
    load_gear_rules,
    recommend_mod_candidates,
    recommend_mod_gem,
    resolve_gear_rules_path,
)
from local_mcp.i18n import GEAR_SLOTS, GameCatalog
from local_mcp.service import FribbelsService, verify_global_zero_conflicts

T = TypeVar("T")

DEFAULT_SEED = int(os.environ.get("E7_PROP_SEED", "20261208"))
RULES_PATH, _ = resolve_gear_rules_path()
RULES_DATA = load_gear_rules(RULES_PATH)

KNOWN_SETS: tuple[str, ...] = tuple(RULES_DATA["sets"]["zh"].keys())
SET_PROTECTED_MAP: dict[str, list[str]] = RULES_DATA["mod_gem"]["set_protected_stats"]
REFORGE_GAINS: dict[str, dict[str, int]] = RULES_DATA["reforge_lv90_gains"]
RANKS: tuple[str, ...] = ("Epic", "Heroic", "Rare", "Good", "Normal")
PERCENT_STATS: tuple[str, ...] = (
    "AttackPercent",
    "HealthPercent",
    "DefensePercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
    "CriticalHitChancePercent",
    "CriticalHitDamagePercent",
)
NON_FLAT_STATS: tuple[str, ...] = PERCENT_STATS + ("Speed",)
FLAT_SUB_LIST: tuple[str, ...] = ("Attack", "Health", "Defense")
ACCOUNT_STAGES: tuple[str, ...] = ("early", "mid_late", "endgame")

SLOT_MAINS: dict[str, tuple[tuple[str, int], ...]] = {
    "Weapon": (("Attack", 500),),
    "Helmet": (("Health", 2700),),
    "Armor": (("Defense", 300),),
    "Necklace": (
        ("CriticalHitDamagePercent", 65),
        ("CriticalHitChancePercent", 55),
        ("HealthPercent", 60),
        ("DefensePercent", 60),
        ("AttackPercent", 60),
        ("Attack", 500),
        ("Health", 2700),
        ("Defense", 300),
    ),
    "Ring": (
        ("AttackPercent", 60),
        ("HealthPercent", 60),
        ("DefensePercent", 60),
        ("EffectivenessPercent", 60),
        ("EffectResistancePercent", 60),
        ("Attack", 500),
        ("Health", 2700),
        ("Defense", 300),
    ),
    "Boots": (
        ("Speed", 40),
        ("AttackPercent", 60),
        ("HealthPercent", 60),
        ("DefensePercent", 60),
        ("Attack", 500),
        ("Health", 2700),
        ("Defense", 300),
    ),
}

# ===========================================================================
# 1. Micro Property-Based Testing Engine + Minimal Counterexample Shrinking
# ===========================================================================


@dataclass
class PropertyFailure(AssertionError):
    """Structured failure raised by `forall` after shrinking to a minimal counterexample."""

    label: str
    seed: int
    trial: int
    shrink_steps: int
    original_example: Any
    minimal_example: Any
    error_message: str

    def __str__(self) -> str:
        def _fmt(obj: Any) -> str:
            try:
                return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=repr)
            except Exception:
                return repr(obj)

        return (
            f"\n[PropertyFailure] {self.label or 'unnamed-property'}\n"
            f"  seed          : {self.seed} (failed on trial #{self.trial})\n"
            f"  shrink_steps  : {self.shrink_steps}\n"
            f"  error         : {self.error_message}\n"
            f"  minimal_case  : {_fmt(self.minimal_example)}\n"
            f"  original_case : {_fmt(self.original_example)}\n"
        )


def shrink_int(value: int, target: int = 0) -> Iterable[int]:
    """Binary-search shrink integer `value` monotonically toward `target`."""
    if value == target:
        return
    seen: set[int] = set()
    if target not in seen:
        seen.add(target)
        yield target
    diff = value - target
    step = diff
    while abs(step) > 1:
        step = int(step / 2)
        cand = value - step
        if cand != value and cand not in seen:
            seen.add(cand)
            yield cand
    adj = value - (1 if diff > 0 else -1)
    if adj != value and adj not in seen:
        seen.add(adj)
        yield adj


def shrink_float(value: float, target: float = 0.0) -> Iterable[float]:
    """Binary-search shrink float `value` toward `target`."""
    if abs(value - target) < 1e-6:
        return
    yield target
    for frac in (0.5, 0.25, 0.75, 0.9):
        cand = round(target + (value - target) * frac, 2)
        if cand != value:
            yield cand


def shrink_list_ddmin(
    seq: list[Any],
    elem_shrink: Callable[[Any], Iterable[Any]] | None = None,
    *,
    min_len: int = 0,
) -> Iterable[list[Any]]:
    """Delta-debugging (ddmin) list shrinker: chunk removal, single-element removal, then element shrinking."""
    n = len(seq)
    if n > min_len:
        # 1) Try removing large contiguous chunks (halves, quarters) first for O(log n) reduction
        chunk = max(1, n // 2)
        while chunk >= 1:
            if n - chunk >= min_len:
                for start in range(0, n, chunk):
                    cand = seq[:start] + seq[start + chunk :]
                    if len(cand) >= min_len and len(cand) < n:
                        yield cand
            if chunk == 1:
                break
            chunk //= 2

    # 2) Shrink individual elements in place
    if elem_shrink is not None:
        for idx, elem in enumerate(seq):
            for s_elem in elem_shrink(elem):
                cand = list(seq)
                cand[idx] = s_elem
                yield cand


def shrink_substat(sub: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """Shrink a single substat dictionary (value binary search, rolls reduction, flag cleanup)."""
    val = sub.get("value")
    if isinstance(val, int) and val > 1:
        for sv in shrink_int(val, target=1):
            c = dict(sub)
            c["value"] = sv
            yield c
    elif isinstance(val, float) and val > 1.0:
        for sv in shrink_float(val, target=1.0):
            c = dict(sub)
            c["value"] = sv
            yield c

    rolls = sub.get("rolls")
    if isinstance(rolls, int) and rolls > 1:
        for sr in shrink_int(rolls, target=1):
            c = dict(sub)
            c["rolls"] = sr
            yield c

    if sub.get("modified"):
        c = dict(sub)
        c.pop("modified", None)
        yield c


def shrink_item(
    item: dict[str, Any],
    *,
    keep_fields: tuple[str, ...] = (),
) -> Iterable[dict[str, Any]]:
    """Domain-aware shrinker for Epic Seven gear dictionaries."""
    keep = set(keep_fields)

    # 1) Shrink substats list via ddmin + per-substat numeric binary search
    subs = item.get("substats")
    if isinstance(subs, list) and subs and "substats" not in keep:
        for s_subs in shrink_list_ddmin(subs, elem_shrink=shrink_substat, min_len=0):
            c = copy.deepcopy(item)
            c["substats"] = s_subs
            yield c

    # 2) Shrink enhance level via canonical checkpoints and binary search
    enh = item.get("enhance")
    if isinstance(enh, int) and enh > 0 and "enhance" not in keep:
        tried: set[int] = set()
        for checkpoint in (0, 3, 6, 9, 12):
            if checkpoint < enh and checkpoint not in tried:
                tried.add(checkpoint)
                c = copy.deepcopy(item)
                c["enhance"] = checkpoint
                yield c
        for se in shrink_int(enh, target=0):
            if se not in tried:
                tried.add(se)
                c = copy.deepcopy(item)
                c["enhance"] = se
                yield c

    # 3) Simplify item level toward canonical levels (85, 88, 90, 78, 70, 56, 45)
    lv = item.get("level")
    if isinstance(lv, int) and "level" not in keep:
        for cand_lv in (85, 88, 90, 78, 70, 56, 45):
            if cand_lv != lv and cand_lv < lv:
                c = copy.deepcopy(item)
                c["level"] = cand_lv
                yield c
        if lv > 45:
            for slv in shrink_int(lv, target=45):
                c = copy.deepcopy(item)
                c["level"] = slv
                yield c

    # 4) Simplify main stat value
    main = item.get("main")
    if isinstance(main, dict) and isinstance(main.get("value"), (int, float)) and main["value"] > 1 and "main" not in keep:
        mval = int(main["value"])
        for smv in shrink_int(mval, target=1):
            c = copy.deepcopy(item)
            c["main"]["value"] = smv
            yield c

    # 5) Simplify categorical fields toward canonical defaults
    if "set" not in keep and item.get("set") not in (None, "SpeedSet"):
        c = copy.deepcopy(item)
        c["set"] = "SpeedSet"
        yield c
    if "gear" not in keep and item.get("gear") not in (None, "Weapon"):
        c = copy.deepcopy(item)
        c["gear"] = "Weapon"
        c["main"] = {"type": "Attack", "value": 500}
        yield c
    if "rank" not in keep and item.get("rank") not in (None, "Epic"):
        c = copy.deepcopy(item)
        c["rank"] = "Epic"
        yield c

    # 6) Strip optional metadata keys one at a time
    for opt_key in ("code", "name", "s", "l", "storage", "reforgeable", "equippedById", "equippedByName"):
        if opt_key not in keep and opt_key in item:
            c = copy.deepcopy(item)
            c.pop(opt_key, None)
            yield c


def shrink_tuple(
    *component_shrinkers: Callable[[Any], Iterable[Any]] | None,
) -> Callable[[tuple[Any, ...]], Iterable[tuple[Any, ...]]]:
    """Compose per-component shrinkers into a tuple shrinker."""

    def _shrink(tup: tuple[Any, ...]) -> Iterable[tuple[Any, ...]]:
        for idx, shrinker in enumerate(component_shrinkers):
            if shrinker is None or idx >= len(tup):
                continue
            for cand_elem in shrinker(tup[idx]):
                lst = list(tup)
                lst[idx] = cand_elem
                yield tuple(lst)

    return _shrink


def shrink_dict_keys(
    field_shrinkers: dict[str, Callable[[Any], Iterable[Any]]],
) -> Callable[[dict[str, Any]], Iterable[dict[str, Any]]]:
    """Compose field-level shrinkers for structured test-case dicts."""

    def _shrink(case: dict[str, Any]) -> Iterable[dict[str, Any]]:
        for key, shrinker in field_shrinkers.items():
            if key not in case:
                continue
            for cand_val in shrinker(case[key]):
                c = copy.deepcopy(case)
                c[key] = cand_val
                yield c

    return _shrink


def _eval_prop(prop: Callable[[T], Any], case: T) -> tuple[bool, str]:
    """Run property on a fresh deep copy of `case`. Returns `(passed, error_message)`."""
    try:
        res = prop(copy.deepcopy(case))
        if res is False:
            return False, "Property returned False"
        return True, ""
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def forall(
    gen: Callable[[random.Random], T],
    prop: Callable[[T], Any],
    *,
    trials: int = 200,
    seed: int = DEFAULT_SEED,
    shrink: Callable[[T], Iterable[T]] | None = None,
    label: str = "",
    max_shrink_steps: int = 200,
) -> int:
    """Execute deterministic property test with automatic minimal counterexample shrinking.

    Returns the number of executed trials when all pass. Raises `PropertyFailure` on violation.
    """
    rng = random.Random(seed)
    for trial in range(1, trials + 1):
        case = gen(rng)
        ok, err_msg = _eval_prop(prop, case)
        if ok:
            continue

        # Counterexample discovered -> greedy minimal shrinking
        original = copy.deepcopy(case)
        best = copy.deepcopy(case)
        best_err = err_msg
        steps = 0

        if shrink is not None:
            while steps < max_shrink_steps:
                improved = False
                for cand in shrink(best):
                    cand_ok, cand_err = _eval_prop(prop, cand)
                    if not cand_ok:
                        best = copy.deepcopy(cand)
                        best_err = cand_err
                        steps += 1
                        improved = True
                        break
                if not improved:
                    break

        raise PropertyFailure(
            label=label,
            seed=seed,
            trial=trial,
            shrink_steps=steps,
            original_example=original,
            minimal_example=best,
            error_message=best_err,
        )

    return trials


# ===========================================================================
# 2. Realistic & Adversarial Gear Generators
# ===========================================================================


def _stat_roll_value(rng: random.Random, stype: str, rolls: int, level: int = 85) -> int:
    """Generate a realistic substat numeric value for `rolls` in 1..6."""
    r = max(1, min(6, rolls))
    if stype == "Speed":
        lo, hi = (2, 5 if level >= 88 else 4)
    elif stype == "CriticalHitChancePercent":
        lo, hi = (3, 6 if level >= 88 else 5)
    elif stype == "CriticalHitDamagePercent":
        lo, hi = (4, 8 if level >= 88 else 7)
    elif stype == "Attack":
        lo, hi = (33, 52 if level >= 88 else 47)
    elif stype == "Health":
        lo, hi = (155, 225 if level >= 88 else 205)
    elif stype == "Defense":
        lo, hi = (26, 40 if level >= 88 else 35)
    else:
        lo, hi = (4, 9 if level >= 88 else 8)
    return sum(rng.randint(lo, hi) for _ in range(r))


def _allowed_substat_pool(gear: str, main_type: str) -> list[str]:
    pool = [st for st in STAT_TYPES if st != main_type]
    if gear == "Weapon":
        pool = [st for st in pool if st not in ("Defense", "DefensePercent")]
    elif gear == "Armor":
        pool = [st for st in pool if st not in ("Attack", "AttackPercent")]
    return pool


def _gen_substats(
    rng: random.Random,
    *,
    gear: str,
    main_type: str,
    level: int,
    enhance: int,
    count: int | None = None,
    required_stats: list[str] | None = None,
    forbidden_stats: set[str] | None = None,
    include_rolls: bool = True,
    rolls_range: tuple[int, int] | None = None,
    allow_modified: bool = True,
) -> list[dict[str, Any]]:
    pool = _allowed_substat_pool(gear, main_type)
    if forbidden_stats:
        pool = [st for st in pool if st not in forbidden_stats]

    chosen: list[str] = []
    for req in required_stats or []:
        if req in pool and req not in chosen:
            chosen.append(req)

    target_cnt = count if count is not None else (4 if enhance >= 12 else rng.choice([3, 4]))
    remaining = [st for st in pool if st not in chosen]
    rng.shuffle(remaining)
    while len(chosen) < target_cnt and remaining:
        chosen.append(remaining.pop())

    # Distribute rolls realistically unless explicit rolls_range is provided
    if rolls_range is not None:
        rolls_list = [rng.randint(rolls_range[0], rolls_range[1]) for _ in chosen]
    else:
        extra_rolls = min(5, max(0, enhance // 3))
        rolls_list = [1] * len(chosen)
        for _ in range(extra_rolls):
            if chosen:
                idx = rng.randrange(len(chosen))
                if rolls_list[idx] < 6:
                    rolls_list[idx] += 1

    mod_idx = rng.randrange(len(chosen)) if (allow_modified and chosen and enhance >= 15 and rng.random() < 0.22) else -1
    subs: list[dict[str, Any]] = []
    for idx, (st, r) in enumerate(zip(chosen, rolls_list)):
        entry: dict[str, Any] = {
            "type": st,
            "value": _stat_roll_value(rng, st, r, level=level),
        }
        if include_rolls:
            entry["rolls"] = r
        if idx == mod_idx:
            entry["modified"] = True
        subs.append(entry)
    return subs


def _gen_item(
    rng: random.Random,
    *,
    item_id: str | None = None,
    levels: tuple[int, ...] = (56, 70, 75, 78, 80, 82, 84, 85, 88, 90),
    enhances: tuple[int, ...] = (0, 3, 6, 9, 12, 15),
    ranks: tuple[str, ...] = RANKS,
    gears: tuple[str, ...] = GEAR_SLOTS,
    sets: tuple[str, ...] = KNOWN_SETS,
    required_stats: list[str] | None = None,
    forbidden_stats: set[str] | None = None,
    include_rolls: bool = True,
    rolls_range: tuple[int, int] | None = None,
    allow_modified: bool = True,
    non_flat_right_only: bool = False,
) -> dict[str, Any]:
    gear = rng.choice(gears)
    rank = rng.choice(ranks)
    level = rng.choice(levels)
    enhance = rng.choice(enhances)
    set_name = rng.choice(sets)

    mains = SLOT_MAINS[gear]
    if non_flat_right_only and gear in ("Necklace", "Ring", "Boots"):
        mains = tuple(m for m in mains if m[0] not in FLAT_STATS)
    main_type, main_val = rng.choice(mains)

    sub_cnt = 4 if (rank == "Epic" or enhance >= 12) else (3 if rank == "Heroic" else rng.choice([2, 3, 4]))
    subs = _gen_substats(
        rng,
        gear=gear,
        main_type=main_type,
        level=level,
        enhance=enhance,
        count=sub_cnt,
        required_stats=required_stats,
        forbidden_stats=forbidden_stats,
        include_rolls=include_rolls,
        rolls_range=rolls_range,
        allow_modified=allow_modified,
    )
    return {
        "id": item_id or f"prop-{rng.randrange(10**9):09d}",
        "gear": gear,
        "set": set_name,
        "rank": rank,
        "level": level,
        "enhance": enhance,
        "main": {"type": main_type, "value": main_val},
        "substats": subs,
        "locked": False,
    }


# ===========================================================================
# 3. In-Memory FakeBackendClient (supports full apply_build & load_and_merge)
# ===========================================================================


class PropertyFakeBackendClient:
    """In-memory backend double for stateful multi-hero zero-conflict & autosave tests."""

    def __init__(self, heroes: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
        self._heroes = copy.deepcopy(heroes)
        self._items = copy.deepcopy(items)
        self._managed_proc = None
        self.is_managed_running = False
        self.builds_added: list[tuple[str, dict[str, Any]]] = []

    def is_alive(self, *, timeout: float = 1.5) -> bool:
        return True

    def ensure_running(self, *, auto_start: bool = True, startup_timeout: float = 25.0) -> dict[str, Any]:
        return {"running": True, "reused": True, "managed_pid": None}

    def in_progress(self) -> bool:
        return False

    def java_info(self) -> dict[str, Any]:
        return {"available": True, "path": "mock-java", "version": "1.8.0_mock", "is_64bit": True}

    def get_all_heroes(self, *, use_reforge_stats: bool = False) -> list[dict[str, Any]]:
        return copy.deepcopy(self._heroes)

    def get_all_items(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._items)

    def set_heroes(self, heroes: list[dict[str, Any]]) -> None:
        self._heroes = copy.deepcopy(heroes)

    def set_items(self, items: list[dict[str, Any]]) -> None:
        self._items = copy.deepcopy(items)

    def merge_heroes(
        self,
        items: list[dict[str, Any]],
        heroes: list[dict[str, Any]],
        *,
        enhance_limit: int = 0,
        hero_filter: str = "fivestar",
    ) -> None:
        del enhance_limit, hero_filter
        self._items = copy.deepcopy(items)
        self._heroes = copy.deepcopy(heroes)

    def merge_items(self, items: list[dict[str, Any]], *, enhance_limit: int = 0) -> None:
        del enhance_limit
        self._items = copy.deepcopy(items)

    def get_hero_by_id(self, hero_id: str, *, use_reforge_stats: bool = False) -> dict[str, Any]:
        del use_reforge_stats
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        return {
            "hero": copy.deepcopy(hero),
            "baseStats": {"atk": 1200, "hp": 5000, "def": 600, "spd": 115, "cr": 15, "cd": 150, "eff": 0, "res": 0, "dac": 5},
        }

    def unequip_hero_by_id(self, hero_id: str) -> None:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero["equipment"] = {}
        for it in self._items:
            if it.get("equippedById") == hero_id:
                it["equippedById"] = None
                it["equippedByName"] = None

    def equip_items_on_hero(
        self, hero_id: str, item_ids: list[str], *, use_reforge_stats: bool = False
    ) -> dict[str, Any]:
        del use_reforge_stats
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero.setdefault("equipment", {})
        for iid in item_ids:
            item = next(it for it in self._items if it["id"] == iid)
            slot = item["gear"]
            # Unequip anything currently sitting in target hero's same slot
            existing = hero["equipment"].get(slot)
            if isinstance(existing, dict) and existing.get("id") and existing["id"] != iid:
                old_slot_item = next((it for it in self._items if it["id"] == existing["id"]), None)
                if old_slot_item is not None:
                    old_slot_item["equippedById"] = None
                    old_slot_item["equippedByName"] = None
            # Strip item cleanly from any previous owner
            prev_owner = item.get("equippedById")
            if prev_owner and prev_owner != hero_id:
                old_h = next((h for h in self._heroes if h["id"] == prev_owner), None)
                if old_h:
                    eq = old_h.get("equipment") or {}
                    cur_in_slot = eq.get(slot)
                    if isinstance(cur_in_slot, dict) and cur_in_slot.get("id") == iid:
                        eq.pop(slot, None)
            item["equippedById"] = hero_id
            item["equippedByName"] = hero["name"]
            hero["equipment"][slot] = copy.deepcopy(item)
        hero["score"] = sum(int(it.get("wss") or 0) for it in hero["equipment"].values())
        return {"hero": copy.deepcopy(hero)}

    def add_build(self, hero_id: str, build: dict[str, Any]) -> None:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero.setdefault("builds", []).append(copy.deepcopy(build))
        self.builds_added.append((hero_id, copy.deepcopy(build)))


def _make_augmented_item(
    item_id: str,
    *,
    gear: str,
    set_name: str = "SpeedSet",
    equipped_by_id: str | None = None,
    equipped_by_name: str | None = None,
) -> dict[str, Any]:
    main_type, main_val = SLOT_MAINS[gear][0]
    raw: dict[str, Any] = {
        "id": item_id,
        "ingameId": item_id,
        "ingameEquippedId": "undefined",
        "gear": gear,
        "set": set_name,
        "rank": "Epic",
        "level": 85,
        "enhance": 15,
        "main": {"type": main_type, "value": main_val},
        "substats": [
            {"type": "Speed", "value": 12, "rolls": 3},
            {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
            {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
            {"type": "AttackPercent" if gear != "Armor" else "HealthPercent", "value": 8, "rolls": 1},
        ],
        "equippedById": equipped_by_id,
        "equippedByName": equipped_by_name,
        "locked": False,
    }
    return augment_item(raw)


def _locate_gear_eval_script() -> Path | None:
    env_p = os.environ.get("E7_GEAR_EVAL_PATH", "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        if p.is_file():
            return p.resolve()
    sibling = ROOT_DIR.parent / "weicoz-skills" / "skills" / "weicoz-epic-seven" / "scripts" / "gear_eval.py"
    if sibling.is_file():
        return sibling.resolve()
    return None


def _load_external_gear_eval(script_path: Path) -> Any:
    mod_name = "_external_weicoz_gear_eval"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, str(script_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load spec from {script_path}")
    mod = importlib.util.module_from_spec(spec)
    # Must register in sys.modules BEFORE exec_module so @dataclass resolves cls.__module__
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ===========================================================================
# 4. Property Test Suite (P0 Self-Test + P1 through P14)
# ===========================================================================


class TestGearAndServiceProperties(unittest.TestCase):
    """Deterministic property-based regression tests for all 14 historical bug classes."""

    catalog: GameCatalog

    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = GameCatalog(ROOT_DIR / "data")

    # ------------------------------------------------------------------
    # P0: Shrinking Engine Self-Test
    # ------------------------------------------------------------------
    def test_P0_shrinking_engine_minimal_counterexample(self) -> None:
        """Verify numeric binary-search, item shrinker, and ddmin sequence shrinker find minimal counterexamples."""
        # 1) Item shrinker: synthetic bug when any substat has Speed >= 10
        def gen_big_item(rng: random.Random) -> dict[str, Any]:
            return {
                "id": "shrink-demo",
                "gear": "Boots",
                "set": "CounterSet",
                "rank": "Heroic",
                "level": 90,
                "enhance": 15,
                "main": {"type": "Speed", "value": 45},
                "substats": [
                    {"type": "AttackPercent", "value": rng.randint(15, 30), "rolls": 4},
                    {"type": "Speed", "value": rng.randint(18, 25), "rolls": 5},
                    {"type": "HealthPercent", "value": rng.randint(15, 30), "rolls": 3},
                    {"type": "DefensePercent", "value": rng.randint(12, 24), "rolls": 3},
                ],
                "code": "extra_code",
            }

        def prop_no_speed_ge_10(it: dict[str, Any]) -> None:
            for s in it.get("substats", []):
                if s.get("type") == "Speed" and s.get("value", 0) >= 10:
                    raise AssertionError("Synthetic speed>=10 failure")

        with self.assertRaises(PropertyFailure) as ctx:
            forall(gen_big_item, prop_no_speed_ge_10, trials=10, seed=DEFAULT_SEED, shrink=shrink_item, label="P0-item")

        pf = ctx.exception
        self.assertGreater(pf.shrink_steps, 0)
        minimal = pf.minimal_example
        self.assertEqual(len(minimal["substats"]), 1)
        self.assertEqual(minimal["substats"][0]["type"], "Speed")
        self.assertEqual(minimal["substats"][0]["value"], 10)
        self.assertEqual(minimal["substats"][0]["rolls"], 1)
        self.assertEqual(minimal["enhance"], 0)
        self.assertEqual(minimal["set"], "SpeedSet")
        self.assertNotIn("code", minimal)

        # 2) ddmin sequence shrinker: synthetic bug when sequence contains both "A" and "B" in order
        def gen_seq(rng: random.Random) -> list[str]:
            noise = [rng.choice(["X", "Y", "Z"]) for _ in range(12)]
            pos_a = rng.randint(0, 5)
            pos_b = rng.randint(pos_a + 1, 12)
            noise.insert(pos_a, "A")
            noise.insert(pos_b, "B")
            return noise

        def prop_no_ab(seq: list[str]) -> None:
            if "A" in seq and "B" in seq and seq.index("A") < seq.index("B"):
                raise AssertionError("Found A before B")

        with self.assertRaises(PropertyFailure) as ctx_seq:
            forall(gen_seq, prop_no_ab, trials=5, seed=DEFAULT_SEED, shrink=shrink_list_ddmin, label="P0-seq")

        self.assertEqual(ctx_seq.exception.minimal_example, ["A", "B"])

    # ------------------------------------------------------------------
    # P1: Lock Field `l`/`locked` Equivalence & Hex `s` Storage Safety
    # ------------------------------------------------------------------
    def test_P1_lock_field_equivalence_and_hex_s_storage_safety(self) -> None:
        """P1: `l` and `locked` (bool/int/str/None) are 100% equivalent; hex `s` never sets `storage`."""
        lock_values: tuple[tuple[Any, bool], ...] = (
            (True, True),
            (False, False),
            (1, True),
            (0, False),
            ("true", True),
            ("TRUE", True),
            ("True", True),
            ("false", False),
            ("FALSE", False),
            ("False", False),
            ("1", True),
            ("0", False),
            ("yes", True),
            ("no", False),
            ("", False),
            (None, False),
        )
        hex_s_samples: tuple[str, ...] = (
            "0x1a3f",
            "deadbeef",
            "1",
            "true",
            "ff00aa",
            "00000001",
            "7fffffff",
        )

        def gen(rng: random.Random) -> dict[str, Any]:
            base = _gen_item(rng, ranks=("Epic", "Heroic", "Rare"))
            base.pop("locked", None)
            base.pop("l", None)
            raw_val, expected_locked = rng.choice(lock_values)
            hex_s = rng.choice(hex_s_samples)
            storage_mode = rng.choice(["absent", False, "false", "0", None, True, "true", 1])
            return {
                "base": base,
                "raw_lock": raw_val,
                "expected_locked": expected_locked,
                "hex_s": hex_s,
                "storage_mode": storage_mode,
            }

        def prop(case: dict[str, Any]) -> None:
            base = case["base"]
            raw_val = case["raw_lock"]
            expected = case["expected_locked"]
            hex_s = case["hex_s"]
            storage_mode = case["storage_mode"]

            item_l = copy.deepcopy(base)
            item_l["l"] = raw_val
            item_l["s"] = hex_s

            item_locked = copy.deepcopy(base)
            item_locked["locked"] = raw_val
            item_locked["s"] = hex_s

            if storage_mode != "absent":
                item_l["storage"] = storage_mode
                item_locked["storage"] = storage_mode

            expected_storage = storage_mode in (True, "true", 1)

            # 1) Raw is_locked equivalence
            self.assertEqual(is_locked(item_l), expected)
            self.assertEqual(is_locked(item_locked), expected)

            # 2) evaluate_piece equivalence on raw items
            ev_l_raw = evaluate_piece(item_l, rules=RULES_DATA)
            ev_locked_raw = evaluate_piece(item_locked, rules=RULES_DATA)
            self.assertEqual(ev_l_raw["locked"], expected)
            self.assertEqual(ev_l_raw, ev_locked_raw)

            # 3) augment_item equivalence + hex `s` never leaks into `storage`
            aug_l = augment_item(copy.deepcopy(item_l))
            aug_locked = augment_item(copy.deepcopy(item_locked))
            self.assertIs(aug_l["locked"], expected)
            self.assertIs(aug_locked["locked"], expected)
            self.assertIs(aug_l["storage"], expected_storage)
            self.assertIs(aug_locked["storage"], expected_storage)
            self.assertEqual(is_locked(aug_l), expected)
            self.assertEqual(is_locked(aug_locked), expected)

            # 4) evaluate_piece equivalence after augmentation
            ev_l_aug = evaluate_piece(aug_l, rules=RULES_DATA)
            ev_locked_aug = evaluate_piece(aug_locked, rules=RULES_DATA)
            self.assertEqual(ev_l_aug, ev_locked_aug)

        forall(
            gen,
            prop,
            trials=250,
            seed=DEFAULT_SEED + 1,
            shrink=shrink_dict_keys({"base": shrink_item}),
            label="P1-lock-equivalence-and-storage-safety",
        )

    # ------------------------------------------------------------------
    # P2: Lv85+15 Reforge ES/GS/Speed Exact Gains & Non-Reforgeable Zero Delta
    # ------------------------------------------------------------------
    def test_P2_lv85_plus15_reforge_es_gs_spd_exact_gains(self) -> None:
        """P2: Lv85+15 reforgeable follows exact reforge_lv90_gains[1..6]; non-85 / <+15 / Gaveleet has 0 delta."""
        gaveleet_names = (
            "Gaveleet's Blade",
            "Gaveleet's Helm",
            "Gaveleet's Armor",
            "Gaveleet's Abyssal Crown",
            "gaveleet's ring",
        )

        def gen(rng: random.Random) -> dict[str, Any]:
            mode = rng.choices(
                ["lv85_p15", "lv85_low_enh", "non85_p15", "gaveleet_85_p15", "flag_false_85_p15"],
                weights=[55, 12, 15, 10, 8],
            )[0]
            if mode == "lv85_p15":
                it = _gen_item(rng, levels=(85,), enhances=(15,), ranks=("Epic", "Heroic"), rolls_range=(1, 6))
                it["name"] = "Wyvern Sovereign Blade"
            elif mode == "lv85_low_enh":
                it = _gen_item(rng, levels=(85,), enhances=(0, 3, 6, 9, 12, 14), ranks=("Epic", "Heroic"), rolls_range=(1, 6))
            elif mode == "non85_p15":
                it = _gen_item(rng, levels=(70, 75, 78, 80, 84, 88, 90), enhances=(15,), ranks=("Epic", "Heroic"), rolls_range=(1, 6))
            elif mode == "gaveleet_85_p15":
                it = _gen_item(rng, levels=(85,), enhances=(15,), ranks=("Epic",), rolls_range=(1, 6))
                it["name"] = rng.choice(gaveleet_names)
            else:
                it = _gen_item(rng, levels=(85,), enhances=(15,), ranks=("Epic", "Heroic"), rolls_range=(1, 6))
                it["reforgeable"] = False
            return it

        def prop(item: dict[str, Any]) -> None:
            eff_lv, _ = resolve_effective_level(item)
            enh = int(item.get("enhance") or 0)
            gs = calc_gs(item, rules=RULES_DATA)
            es = estimate_ingame_es(item, eff_lv, use_reforged=False, rules=RULES_DATA)
            spd = int(round(sum(float(s.get("value") or 0) for s in item.get("substats", []) if s.get("type") == "Speed")))

            ref_gs, ref_es, ref_spd = estimate_reforged_lv90(item, rules=RULES_DATA)

            explicit_no = "reforgeable" in item and item["reforgeable"] is not None and not bool(item["reforgeable"])
            should_reforge = (eff_lv == 85) and (enh == 15) and (not is_gaveleets(item)) and (not explicit_no)

            if not should_reforge:
                self.assertEqual((ref_gs, ref_es, ref_spd), (gs, es, spd))
                return

            self.assertGreaterEqual(ref_gs, gs)
            self.assertGreaterEqual(ref_es, es)
            self.assertGreaterEqual(ref_spd, spd)

            # Verify exact gain table from gear_rules.json["reforge_lv90_gains"]
            expected_subs = []
            expected_spd = 0.0
            for s in item.get("substats", []):
                st = str(s["type"])
                val = float(s["value"])
                rolls = max(1, min(6, int(s["rolls"])))
                gain = REFORGE_GAINS[st][str(rolls)]
                new_val = val + gain
                expected_subs.append({"type": st, "value": new_val})
                if st == "Speed":
                    expected_spd += new_val

            exp_ref_gs = calc_gs({"substats": expected_subs}, rules=RULES_DATA)
            exp_ref_es = round(exp_ref_gs + RULES_DATA["es_bonus_anchors"]["90"][5], 1)
            exp_ref_spd = int(round(expected_spd))
            self.assertEqual(ref_gs, exp_ref_gs)
            self.assertEqual(ref_es, exp_ref_es)
            self.assertEqual(ref_spd, exp_ref_spd)

        forall(gen, prop, trials=250, seed=DEFAULT_SEED + 2, shrink=shrink_item, label="P2-lv85-reforge-exact-gains")

    # ------------------------------------------------------------------
    # P3: `reforged` / `unreforged` Dual Mod Gem Tables (Rolls 1..6)
    # ------------------------------------------------------------------
    def test_P3_mod_gem_dual_table_reforged_unreforged_rolls_1_to_6(self) -> None:
        """P3: `recommend_mod_gem` splits reforged (Lv90 + Lv85 post-reforge ES) vs unreforged (Lv88/85), rolls 1..6, no crashes."""
        ref_tbl = RULES_DATA["mod_gem"]["reforged_greater_ranges"]
        unref_tbl = RULES_DATA["mod_gem"]["unreforged_greater_ranges"]
        roll_q = float(RULES_DATA["mod_gem"]["expected_roll_quality"])

        # Static table sanity: every stat has rolls "1".."6" and reforged >= unreforged
        for st in STAT_TYPES:
            for r in range(1, 7):
                r_lo, r_hi = ref_tbl[st][str(r)]
                u_lo, u_hi = unref_tbl[st][str(r)]
                self.assertLessEqual(r_lo, r_hi)
                self.assertLessEqual(u_lo, u_hi)
                self.assertGreaterEqual(r_hi, u_hi)
                self.assertGreaterEqual(r_lo, u_lo)

        def gen(rng: random.Random) -> dict[str, Any]:
            lv = rng.choice([78, 85, 88, 90])
            # Include boundary out-of-range rolls 0 and 7 occasionally to ensure safe clamping
            rolls_rng = (1, 6) if rng.random() < 0.85 else (0, 7)
            # Include at least one flat waste stat frequently so candidate plans are actively scored
            req = [rng.choice(FLAT_SUB_LIST)] if rng.random() < 0.7 else None
            return _gen_item(
                rng,
                levels=(lv,),
                enhances=(15,),
                ranks=("Epic", "Heroic"),
                required_stats=req,
                rolls_range=rolls_rng,
                allow_modified=True,
                non_flat_right_only=True,
            )

        def prop(item: dict[str, Any]) -> None:
            eff_lv, _ = resolve_effective_level(item)
            res = recommend_mod_gem(item, rules=RULES_DATA)

            if eff_lv <= 84:
                self.assertFalse(res["eligible"])
                self.assertFalse(res["recommended"])
                self.assertEqual(res["range_tier"], "unreforged")
                return

            expected_tier = "reforged" if eff_lv >= 90 else "unreforged"
            self.assertEqual(res["range_tier"], expected_tier)

            if res["expected_range"] is not None:
                tgt = res["target_stat"]
                clamped_r = max(1, min(6, int(res["source_rolls"])))
                active_tbl = ref_tbl if expected_tier == "reforged" else unref_tbl
                exp_lo, exp_hi = active_tbl[tgt][str(clamped_r)]
                self.assertEqual(res["expected_range"], [exp_lo, exp_hi])
                self.assertAlmostEqual(res["expected_value"], round(exp_lo + (exp_hi - exp_lo) * roll_q, 1), places=1)

                # For reforgeable Lv85+15, post_mod_reforged_es MUST be computed using reforged_greater_ranges
                if eff_lv == 85 and not is_gaveleets(item):
                    _, ref_es, _ = estimate_reforged_lv90(item, rules=RULES_DATA)
                    src_st = res["source_stat"]
                    src_val = float(res["source_value"])
                    ref_src_gain = REFORGE_GAINS[src_st][str(clamped_r)]
                    ref_lo, ref_hi = ref_tbl[tgt][str(clamped_r)]
                    ref_tgt_exp = round(ref_lo + (ref_hi - ref_lo) * roll_q, 1)
                    weights = RULES_DATA["substat_gs_weights"]
                    divisors = RULES_DATA["flat_gs_divisors"]

                    def _gs_val(st: str, v: float) -> float:
                        return v * weights[st] if st in weights else v / divisors[st]

                    expected_post_ref_es = round(ref_es - _gs_val(src_st, src_val + ref_src_gain) + _gs_val(tgt, ref_tgt_exp), 1)
                    self.assertAlmostEqual(res["post_mod_reforged_es"], expected_post_ref_es, places=1)

        forall(gen, prop, trials=250, seed=DEFAULT_SEED + 3, shrink=shrink_item, label="P3-dual-mod-gem-tables")

    # ------------------------------------------------------------------
    # P4: Never Mod Away Speed
    # ------------------------------------------------------------------
    def test_P4_never_mod_away_speed(self) -> None:
        """P4: Any item with Speed substat NEVER recommends swapping Speed away into another stat."""

        def gen(rng: random.Random) -> tuple[dict[str, Any], bool]:
            # Non-Speed main so Speed is always legal as a substat
            gear = rng.choice(GEAR_SLOTS)
            it = _gen_item(
                rng,
                levels=(85, 88, 90),
                enhances=(9, 12, 15),
                ranks=("Epic", "Heroic"),
                gears=(gear,),
                required_stats=["Speed"],
                allow_modified=True,
                non_flat_right_only=True,
            )
            # Ensure main is not Speed so Speed substat is definitely present
            if it["main"]["type"] == "Speed":
                it["main"] = {"type": "AttackPercent", "value": 60}
                if not any(s["type"] == "Speed" for s in it["substats"]):
                    it["substats"][0] = {"type": "Speed", "value": rng.randint(2, 16), "rolls": rng.randint(1, 4)}
            # Occasionally force modified=True directly on the Speed substat to test locked-slot Speed protection
            if rng.random() < 0.30:
                for s in it["substats"]:
                    s.pop("modified", None)
                spd_sub = next(s for s in it["substats"] if s["type"] == "Speed")
                spd_sub["modified"] = True
                spd_sub["value"] = rng.randint(2, 5)
                spd_sub["rolls"] = rng.randint(1, 3)
            allow_spd_target = rng.choice([False, True])
            return it, allow_spd_target

        def prop(case: tuple[dict[str, Any], bool]) -> None:
            item, allow_spd_target = case
            res = recommend_mod_gem(item, rules=RULES_DATA, allow_speed_target=allow_spd_target)

            # 1) Unmodified items MUST NEVER select Speed as source_stat
            if not res["locked_to_modified_slot"]:
                self.assertNotEqual(res["source_stat"], "Speed")

            # 2) Even if modified slot IS Speed, NEVER recommend modding Speed away into a non-Speed stat
            if res["source_stat"] == "Speed" and res["target_stat"]:
                self.assertEqual(res["target_stat"], "Speed")
            if res["recommended"] and res["source_stat"] == "Speed":
                self.assertEqual(res["target_stat"], "Speed")

            # 3) Default allow_speed_target=False never targets Speed
            if not allow_spd_target:
                self.assertNotEqual(res["target_stat"], "Speed")

        forall(
            gen,
            prop,
            trials=250,
            seed=DEFAULT_SEED + 4,
            shrink=shrink_tuple(shrink_item, None),
            label="P4-never-mod-away-speed",
        )

    # ------------------------------------------------------------------
    # P5: Set-Protected Core Stats Protection
    # ------------------------------------------------------------------
    def test_P5_set_protected_core_stats_never_modded_away(self) -> None:
        """P5: Core stats in `gear_rules.json` `mod_gem.set_protected_stats` are NEVER recommended to be modded away."""
        protected_sets = tuple(SET_PROTECTED_MAP.keys())

        def gen(rng: random.Random) -> dict[str, Any]:
            set_name = rng.choice(protected_sets)
            core_stats = SET_PROTECTED_MAP[set_name]
            core_stat = rng.choice(core_stats)
            # Pick a gear where core_stat is allowed as substat
            valid_gears = [
                g
                for g in GEAR_SLOTS
                if not (g == "Weapon" and core_stat in ("Defense", "DefensePercent"))
                and not (g == "Armor" and core_stat in ("Attack", "AttackPercent"))
            ]
            gear = rng.choice(valid_gears)
            it = _gen_item(
                rng,
                levels=(85, 88, 90),
                enhances=(9, 12, 15),
                ranks=("Epic", "Heroic"),
                gears=(gear,),
                sets=(set_name,),
                required_stats=[core_stat],
                allow_modified=True,
                non_flat_right_only=True,
            )
            if it["main"]["type"] == core_stat:
                alt = "HealthPercent" if core_stat != "HealthPercent" else "Speed"
                it["main"] = {"type": alt, "value": 60 if alt != "Speed" else 40}
            if not any(s["type"] == core_stat for s in it["substats"]):
                it["substats"][0] = {"type": core_stat, "value": rng.randint(4, 10), "rolls": 1}
            # Sometimes mark the protected stat as modified=True to verify it still can't be swapped away
            if rng.random() < 0.25:
                for s in it["substats"]:
                    s.pop("modified", None)
                next(s for s in it["substats"] if s["type"] == core_stat)["modified"] = True
            return it

        def prop(item: dict[str, Any]) -> None:
            protected = set(SET_PROTECTED_MAP.get(item["set"], []))
            res = recommend_mod_gem(item, rules=RULES_DATA)

            if not res["locked_to_modified_slot"]:
                self.assertNotIn(res["source_stat"], protected)
            else:
                if res["source_stat"] in protected and res["target_stat"]:
                    self.assertEqual(res["target_stat"], res["source_stat"])

        forall(gen, prop, trials=250, seed=DEFAULT_SEED + 5, shrink=shrink_item, label="P5-set-core-stats-protected")

    # ------------------------------------------------------------------
    # P6: Mod Gem Net GS Delta >= -2.0 & Remod >= +3.0 Thresholds
    # ------------------------------------------------------------------
    def test_P6_mod_gem_net_gs_delta_and_remod_thresholds(self) -> None:
        """P6: Any recommended mod satisfies `net_total_gs_delta >= -2.0`, `effective_gs_gain >= 4.0`, and remod `>= +3.0`."""
        min_net = float(RULES_DATA["mod_gem"]["min_net_total_gs_delta"])
        min_eff = float(RULES_DATA["mod_gem"]["min_effective_gs_gain"])
        min_remod = float(RULES_DATA["mod_gem"]["min_remod_net_total_gs_delta"])
        min_remod_spd = float(RULES_DATA["mod_gem"]["min_remod_speed_gain"])

        def gen(rng: random.Random) -> tuple[dict[str, Any], bool]:
            it = _gen_item(
                rng,
                levels=(85, 88, 90),
                enhances=(9, 12, 15),
                ranks=("Epic", "Heroic"),
                allow_modified=False,
                non_flat_right_only=True,
            )
            mode = rng.choice(["unmodified", "remod_same_low", "remod_swap", "remod_spd"])
            allow_spd = False
            if mode == "remod_same_low" and it["substats"]:
                idx = rng.randrange(len(it["substats"]))
                it["substats"][idx]["modified"] = True
                it["substats"][idx]["rolls"] = rng.randint(1, 4)
                # Intentionally test boundary low/mid values near +3.0 GS threshold
                it["substats"][idx]["value"] = rng.randint(1, 14)
            elif mode == "remod_swap" and it["substats"]:
                idx = rng.randrange(len(it["substats"]))
                it["substats"][idx]["modified"] = True
                it["substats"][idx]["rolls"] = rng.randint(1, 3)
            elif mode == "remod_spd" and it["substats"]:
                allow_spd = True
                if it["main"]["type"] == "Speed":
                    it["main"] = {"type": "AttackPercent", "value": 60}
                spd_sub = next((s for s in it["substats"] if s["type"] == "Speed"), None)
                if spd_sub is None:
                    it["substats"][0] = {"type": "Speed", "value": rng.randint(2, 10), "rolls": rng.randint(1, 4)}
                    spd_sub = it["substats"][0]
                spd_sub["modified"] = True
            return it, allow_spd

        def prop(case: tuple[dict[str, Any], bool]) -> None:
            item, allow_spd = case
            res = recommend_mod_gem(item, rules=RULES_DATA, allow_speed_target=allow_spd)
            if not res["recommended"]:
                return

            self.assertGreaterEqual(res["effective_gs_gain"], min_eff)
            self.assertGreaterEqual(res["net_total_gs_delta"], min_net)

            is_remod = bool(res["locked_to_modified_slot"]) or (res["source_stat"] == res["target_stat"])
            if is_remod:
                if res["source_stat"] == "Speed" and res["target_stat"] == "Speed":
                    self.assertGreaterEqual(res["expected_value"] - res["source_value"], min_remod_spd)
                self.assertGreaterEqual(res["net_total_gs_delta"], min_remod)

        forall(
            gen,
            prop,
            trials=250,
            seed=DEFAULT_SEED + 6,
            shrink=shrink_tuple(shrink_item, None),
            label="P6-mod-gem-net-gs-and-remod-thresholds",
        )

        # Also validate recommend_mod_candidates batch output respects the exact same thresholds
        rng = random.Random(DEFAULT_SEED + 601)
        batch = [gen(rng)[0] for _ in range(80)]
        for it, mod_info in recommend_mod_candidates(batch, rules=RULES_DATA, min_enhance=9):
            self.assertTrue(mod_info["recommended"])
            self.assertGreaterEqual(mod_info["effective_gs_gain"], min_eff)
            self.assertGreaterEqual(mod_info["net_total_gs_delta"], min_net)
            if mod_info["locked_to_modified_slot"] or mod_info["source_stat"] == mod_info["target_stat"]:
                self.assertGreaterEqual(mod_info["net_total_gs_delta"], min_remod)

    # ------------------------------------------------------------------
    # P7: Stoploss (`❌`) and `mod_potential` Strictly Mutually Exclusive
    # ------------------------------------------------------------------
    def test_P7_stoploss_and_mod_potential_strict_mutual_exclusion(self) -> None:
        """P7: Whenever `evaluate_piece` returns `❌`, `mod_potential`/`mod_advice` MUST be disabled."""

        def gen(rng: random.Random) -> tuple[dict[str, Any], str]:
            stage = rng.choice(ACCOUNT_STAGES)
            # Mix general random items with adversarial stoploss items that would look tempting to mod_gem
            if rng.random() < 0.50:
                it = _gen_item(
                    rng,
                    levels=(85, 88, 90),
                    enhances=(9, 12, 15),
                    ranks=("Epic", "Heroic"),
                    sets=("SpeedSet", "HealthSet", "CriticalSet", "HitSet", "AttackSet", "DestructionSet"),
                    required_stats=[rng.choice(FLAT_SUB_LIST)],
                    rolls_range=(1, 2),
                    allow_modified=False,
                )
                # Drive ES low so stoploss triggers often even though 3 subs synergize + 1 flat has rolls=1
                for s in it["substats"]:
                    s["value"] = max(2, int(s["value"] * 0.55))
            else:
                it = _gen_item(rng, allow_modified=True)
            return it, stage

        def prop(case: tuple[dict[str, Any], str]) -> None:
            item, stage = case
            ev = evaluate_piece(item, stage=stage, rules=RULES_DATA)
            if ev["verdict"].startswith("❌"):
                self.assertFalse(ev["mod_potential"]["recommended"])
                self.assertFalse(ev["mod_potential"]["high_mod_potential"])
                self.assertFalse(ev["mod_advice"]["recommended"])
                self.assertFalse(ev["mod_advice"]["high_mod_potential"])
                self.assertNotIn("💎高变换潜能", ev["verdict"])

        forall(
            gen,
            prop,
            trials=300,
            seed=DEFAULT_SEED + 7,
            shrink=shrink_tuple(shrink_item, None),
            label="P7-stoploss-mod-potential-mutex",
        )

        # Batch recommend_mod_candidates MUST also exclude every stoploss piece
        rng = random.Random(DEFAULT_SEED + 701)
        items = [gen(rng)[0] for _ in range(100)]
        prof = build_account_profile([], stage_override="mid_late", rules=RULES_DATA)
        for it, mod_info in recommend_mod_candidates(items, rules=RULES_DATA, min_enhance=9, profile=prof):
            ev = evaluate_piece(it, profile=prof, rules=RULES_DATA)
            self.assertFalse(ev["verdict"].startswith("❌"), f"Stoploss item leaked into mod candidates: {ev['verdict']}")
            self.assertTrue(mod_info["recommended"])

    # ------------------------------------------------------------------
    # P8: Lv88+0 Single-Flat Stoploss Interception (< 31.0)
    # ------------------------------------------------------------------
    def test_P8_lv88_plus0_single_flat_intercept(self) -> None:
        """P8: Lv88+0 Epic with 1 flat substat, ES < single_flat_plus0 (31.0+delta), no Track B/K8 -> `❌`."""
        base_cut = float(RULES_DATA["stage_thresholds"]["epic_88_plus"]["single_flat_plus0"])
        self.assertEqual(base_cut, 31.0)
        # Pick synergized non-flat triples to prove single_flat_plus0 intercepts even cohesive pieces
        cohesive_triples = (
            ("AttackPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent"),
            ("HealthPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent"),
            ("HealthPercent", "DefensePercent", "EffectResistancePercent"),
            ("HealthPercent", "DefensePercent", "EffectivenessPercent"),
        )

        def gen(rng: random.Random) -> tuple[dict[str, Any], str]:
            stage = rng.choice(ACCOUNT_STAGES)
            prof = build_account_profile([], stage_override=stage, rules=RULES_DATA)
            cut = round(base_cut + float(prof["plus0_strictness_delta"]), 1)

            # Use non-conflicting known set (including scarce sets like ImmunitySet/PenetrationSet!)
            set_name = rng.choice(("SpeedSet", "HealthSet", "ImmunitySet", "PenetrationSet", "CounterSet"))
            gear = rng.choice(("Weapon", "Helmet", "Armor", "Boots"))
            mains = [m for m in SLOT_MAINS[gear] if m[0] not in FLAT_STATS] if gear == "Boots" else list(SLOT_MAINS[gear])
            main_type, main_val = rng.choice(mains)

            # Pick 3 non-flat subs (no Speed -> guarantees no Track B!) + 1 flat sub
            triple = list(rng.choice(cohesive_triples))
            allowed = set(_allowed_substat_pool(gear, main_type))
            non_flats = [st for st in triple if st in allowed]
            if len(non_flats) < 3:
                extras = [st for st in PERCENT_STATS if st in allowed and st not in non_flats]
                rng.shuffle(extras)
                while len(non_flats) < 3 and extras:
                    non_flats.append(extras.pop())
            flat_choices = [f for f in FLAT_SUB_LIST if f in allowed]
            flat_st = rng.choice(flat_choices)

            # Construct realistic +0 values whose ES is strictly below `cut`
            subs: list[dict[str, Any]] = []
            for st in non_flats[:3]:
                if st == "CriticalHitChancePercent":
                    val = rng.randint(3, 4)
                elif st == "CriticalHitDamagePercent":
                    val = rng.randint(4, 6)
                else:
                    val = rng.randint(4, 7)
                subs.append({"type": st, "value": val, "rolls": 1})
            flat_val = {"Attack": rng.randint(33, 45), "Health": rng.randint(160, 210), "Defense": rng.randint(26, 35)}[flat_st]
            subs.append({"type": flat_st, "value": flat_val, "rolls": 1})

            it = {
                "id": f"p8-{rng.randrange(10**9):09d}",
                "gear": gear,
                "set": set_name,
                "rank": "Epic",
                "level": 88,
                "enhance": 0,
                "main": {"type": main_type, "value": main_val},
                "substats": subs,
                "locked": False,
            }
            # Trim one substat if randomly over `cut` so precondition ES < cut holds strictly
            while estimate_ingame_es(it, 88, rules=RULES_DATA) >= cut:
                for s in it["substats"]:
                    if s["value"] > 2:
                        s["value"] = max(1, s["value"] - 1)
            return it, stage

        def prop(case: tuple[dict[str, Any], str]) -> None:
            item, stage = case
            prof = build_account_profile([], stage_override=stage, rules=RULES_DATA)
            cut = round(base_cut + float(prof["plus0_strictness_delta"]), 1)
            es = estimate_ingame_es(item, 88, rules=RULES_DATA)
            self.assertLess(es, cut)

            ev = evaluate_piece(item, profile=prof, rules=RULES_DATA)
            self.assertTrue(
                ev["verdict"].startswith("❌"),
                f"Expected Lv88+0 single-flat intercept (<{cut}, es={es}), got: {ev['verdict']}",
            )

        forall(
            gen,
            prop,
            trials=200,
            seed=DEFAULT_SEED + 8,
            shrink=shrink_tuple(shrink_item, None),
            label="P8-lv88-plus0-single-flat-intercept",
        )

    # ------------------------------------------------------------------
    # P9: K8 +15 Unconditional Protection
    # ------------------------------------------------------------------
    def test_P9_k8_plus15_unconditional_protection(self) -> None:
        """P9: Any Lv85/88/90 +15 Epic/Heroic piece hitting K8 single-stat extreme is NEVER stoplossed."""
        k8_gt9 = RULES_DATA["k_archetypes"]["K8"]["thresholds_gt_9"]
        k8_triggers: tuple[tuple[str, int], ...] = (
            ("AttackPercent", int(k8_gt9["pct"])),
            ("HealthPercent", int(k8_gt9["pct"])),
            ("DefensePercent", int(k8_gt9["pct"])),
            ("EffectivenessPercent", int(k8_gt9["pct"])),
            ("EffectResistancePercent", int(k8_gt9["pct"])),
            ("CriticalHitDamagePercent", int(k8_gt9["cd"])),
            ("CriticalHitChancePercent", int(k8_gt9["cr"])),
            ("Speed", int(k8_gt9["spd"])),
        )

        def gen(rng: random.Random) -> tuple[dict[str, Any], str]:
            stage = rng.choice(ACCOUNT_STAGES)
            k8_stat, k8_min = rng.choice(k8_triggers)
            valid_gears = [
                g
                for g in GEAR_SLOTS
                if not (g == "Weapon" and k8_stat == "DefensePercent")
                and not (g == "Armor" and k8_stat == "AttackPercent")
            ]
            gear = rng.choice(valid_gears)
            # Deliberately pick terrible mains (even flat right mains or conflicting mains) to stress K8 bypass
            mains = [m for m in SLOT_MAINS[gear] if m[0] != k8_stat]
            main_type, main_val = rng.choice(mains)

            k8_val = rng.randint(k8_min, k8_min + 10)
            pool = [st for st in _allowed_substat_pool(gear, main_type) if st != k8_stat]
            rng.shuffle(pool)
            # Fill remaining 3 subs with deliberately tiny / flat junk so total ES stays very low
            junk_subs: list[dict[str, Any]] = [{"type": k8_stat, "value": k8_val, "rolls": rng.randint(4, 6)}]
            for st in pool[:3]:
                low_v = 2 if st == "Speed" else (30 if st in FLAT_STATS else 4)
                junk_subs.append({"type": st, "value": low_v, "rolls": 1})

            it = {
                "id": f"p9-{rng.randrange(10**9):09d}",
                "gear": gear,
                "set": rng.choice(KNOWN_SETS),
                "rank": rng.choice(("Epic", "Heroic")),
                "level": rng.choice((85, 88, 90)),
                "enhance": 15,
                "main": {"type": main_type, "value": main_val},
                "substats": junk_subs,
                "locked": False,
            }
            return it, stage

        def prop(case: tuple[dict[str, Any], str]) -> None:
            item, stage = case
            ev = evaluate_piece(item, stage=stage, rules=RULES_DATA)
            self.assertFalse(
                ev["verdict"].startswith("❌"),
                f"K8 +15 piece was wrongly stoplossed under stage={stage}: {ev['verdict']}",
            )
            self.assertTrue(
                any("K8" in a for a in ev["archetypes"]),
                f"Expected K8 in archetypes, got {ev['archetypes']}",
            )

        forall(
            gen,
            prop,
            trials=200,
            seed=DEFAULT_SEED + 9,
            shrink=shrink_tuple(shrink_item, None),
            label="P9-k8-plus15-protection",
        )

    # ------------------------------------------------------------------
    # P10: <=Lv84 Full Legacy Level Coverage + `esh1_` Lv78 Correction
    # ------------------------------------------------------------------
    def test_P10_lv45_to_84_legacy_levels_and_esh1_lv78_correction(self) -> None:
        """P10: Lv45-Lv84 evaluate safely with no reforge/mod; `esh1_` Lv56 with Lv78 main resolves to Lv78."""

        # Part A: Full Lv45..84 coverage across all enhances, ranks, gears, sets
        def gen_legacy(rng: random.Random) -> dict[str, Any]:
            lv = rng.randint(45, 84)
            enh = rng.randint(0, 15)
            it = _gen_item(rng, levels=(lv,), enhances=(enh,), ranks=RANKS, allow_modified=True)
            # Non-esh1 code so Lv56 stays Lv56
            it["code"] = f"legacy_{lv}_{rng.randint(1, 999)}"
            return it

        def prop_legacy(item: dict[str, Any]) -> None:
            raw_lv = item["level"]
            aug = augment_item(copy.deepcopy(item))
            eff_lv, corrected = resolve_effective_level(aug)
            self.assertEqual(eff_lv, raw_lv)
            self.assertFalse(corrected)

            gs = calc_gs(aug, rules=RULES_DATA)
            es = estimate_ingame_es(aug, eff_lv, rules=RULES_DATA)
            spd = int(round(sum(float(s.get("value") or 0) for s in aug["substats"] if s.get("type") == "Speed")))
            self.assertGreater(es, 0.0)
            self.assertEqual(estimate_reforged_lv90(aug, rules=RULES_DATA), (gs, es, spd))

            mod = recommend_mod_gem(aug, rules=RULES_DATA)
            self.assertFalse(mod["eligible"])
            self.assertFalse(mod["recommended"])

            ev = evaluate_piece(aug, rules=RULES_DATA)
            self.assertEqual(ev["effective_level"], raw_lv)
            self.assertEqual(ev["es"], es)

        forall(gen_legacy, prop_legacy, trials=150, seed=DEFAULT_SEED + 10, shrink=shrink_item, label="P10a-lv45-84-safety")

        # Batch smoke across Lv81-84 +15 low-GS pieces (v2.2 black-hole regression)
        rng_b = random.Random(DEFAULT_SEED + 1001)
        legacy_batch = [gen_legacy(rng_b) for _ in range(30)]
        batch_report = evaluate_enhance_and_reforge(legacy_batch, self.catalog, top_n=50)
        self.assertEqual(batch_report["summary"]["total_items_scanned"], 30)

        # Part B: Origin `esh1_*` Lv56 -> Lv78 correction across all 11 ORIGIN_LV78_MAIN_SIGNATURES
        sig_pairs = tuple(ORIGIN_LV78_MAIN_SIGNATURES.items())

        def gen_esh1(rng: random.Random) -> dict[str, Any]:
            mtype, mval = rng.choice(sig_pairs)
            it = _gen_item(rng, levels=(56,), enhances=(15,), ranks=("Epic", "Heroic"), allow_modified=False)
            it["code"] = f"esh1_{rng.choice(['gift', 'event', 'abyss', 'origin'])}_{rng.randint(100, 999)}"
            it["main"] = {"type": mtype, "value": mval}
            # Ensure substats don't duplicate main_type
            it["substats"] = [s for s in it["substats"] if s["type"] != mtype] or [{"type": "Speed", "value": 8, "rolls": 2}]
            return it

        def prop_esh1(item: dict[str, Any]) -> None:
            eff_lv, corrected = resolve_effective_level(item)
            self.assertEqual(eff_lv, 78)
            self.assertTrue(corrected)

            ev = evaluate_piece(item, rules=RULES_DATA)
            self.assertEqual(ev["effective_level"], 78)
            # ES must use Lv78+15 anchor (22.5), NOT Lv56 scaled anchor
            expected_es = round(calc_gs(item, rules=RULES_DATA) + RULES_DATA["es_bonus_anchors"]["78"][5], 1)
            self.assertEqual(ev["es"], expected_es)

            # Negative control: stripping `esh1_` prefix must NOT trigger Lv78 correction
            ctrl = copy.deepcopy(item)
            ctrl["code"] = "normal_56_item"
            ctrl_lv, ctrl_corr = resolve_effective_level(ctrl)
            self.assertEqual(ctrl_lv, 56)
            self.assertFalse(ctrl_corr)

        forall(gen_esh1, prop_esh1, trials=100, seed=DEFAULT_SEED + 102, shrink=shrink_item, label="P10b-esh1-lv78-correction")

    # ------------------------------------------------------------------
    # P11: Unknown New Sets Protection (`set_might`, `set_weak`, `set_future_*`)
    # ------------------------------------------------------------------
    def test_P11_unknown_new_sets_scarce_protection(self) -> None:
        """P11: Unknown sets (`set_might`, `set_weak`, `set_future_*`) -> scarce/unknown protection, never `❌`, Chinese hint."""

        def gen(rng: random.Random) -> tuple[dict[str, Any], str]:
            stage = rng.choice(ACCOUNT_STAGES)
            unk_set = rng.choice([
                "set_might",
                "set_weak",
                f"set_future_{rng.randint(1, 9999)}",
                f"OriginFutureSet_{rng.randint(1, 999)}",
            ])
            # Include all kinds of bad pieces (low ES, dual flat, flat right, +15 trash, Lv70) to stress protection
            it = _gen_item(
                rng,
                levels=(56, 70, 78, 84, 85, 88, 90),
                enhances=(0, 3, 6, 9, 12, 15),
                ranks=("Epic", "Heroic"),
                sets=(unk_set,),
                allow_modified=True,
            )
            return it, stage

        def prop(case: tuple[dict[str, Any], str]) -> None:
            item, stage = case
            set_name = item["set"]
            ev = evaluate_piece(item, stage=stage, rules=RULES_DATA)
            self.assertEqual(ev["scarcity"], "unknown")
            self.assertFalse(
                ev["verdict"].startswith("❌"),
                f"Unknown set {set_name!r} was wrongly stoplossed: {ev['verdict']}",
            )
            # If verdict fell into unknown/scarce protection branch, it MUST carry Chinese unknown-set hint
            if ev["verdict"].startswith(("⚠️未知新套装保护", "⚠️+15稀缺套保护", "⚠️稀缺套", "💎稀缺套")):
                self.assertIn("未知新套装", ev["verdict"])
                self.assertIn(set_name, ev["verdict"])

            # Account profile detects unknown set cleanly
            prof = build_account_profile([item], rules=RULES_DATA)
            self.assertIn(set_name, prof["unknown_sets"])

        forall(
            gen,
            prop,
            trials=200,
            seed=DEFAULT_SEED + 11,
            shrink=shrink_tuple(lambda it: shrink_item(it, keep_fields=("set", "rank")), None),
            label="P11-unknown-sets-protection",
        )

        # Batch evaluator MUST NEVER place Epic/Heroic unknown-set gear into stoploss or plus15_retire
        rng_b = random.Random(DEFAULT_SEED + 1101)
        unk_batch = [augment_item(gen(rng_b)[0]) for _ in range(40)]
        rep = evaluate_enhance_and_reforge(unk_batch, self.catalog, top_n=100)
        self.assertEqual(rep["enhance_stoploss_top"], [])
        self.assertEqual(rep["plus15_retire_top"], [])

    # ------------------------------------------------------------------
    # P12: `apply_build` Global Zero-Conflict & Protected Hero Invariant
    # ------------------------------------------------------------------
    def test_P12_apply_build_global_zero_conflicts_and_protected_heroes(self) -> None:
        """P12: Arbitrary multi-hero apply/steal/protect/rollback sequences ALWAYS maintain 0 conflicts & hero protection."""
        hero_specs = (
            ("hero-a", "Adventurer Ras", "冒险家拉斯"),
            ("hero-b", "New Moon Luna", "新月露娜"),
            ("hero-c", "Sigret", "赛珂兰特"),
            ("hero-d", "Tamarinne", "塔玛林尔"),
        )
        all_item_ids_by_slot: dict[str, list[str]] = {
            slot: [f"h{hi}-{slot}" for hi in range(len(hero_specs))] + [f"sp{si}-{slot}" for si in range(2)]
            for slot in GEAR_SLOTS
        }

        template_heroes: list[dict[str, Any]] = []
        template_items: list[dict[str, Any]] = []
        for hi, (hid, hname, _) in enumerate(hero_specs):
            h_items = [
                _make_augmented_item(f"h{hi}-{slot}", gear=slot, equipped_by_id=hid, equipped_by_name=hname)
                for slot in GEAR_SLOTS
            ]
            template_items.extend(h_items)
            template_heroes.append(
                {
                    "id": hid,
                    "name": hname,
                    "stars": 6,
                    "rarity": 5,
                    "attribute": "fire",
                    "role": "knight",
                    "spd": 220,
                    "hp": 18000,
                    "def": 1300,
                    "atk": 2200,
                    "score": 380,
                    "sets": [0] * 24,
                    "equipment": {it["gear"]: copy.deepcopy(it) for it in h_items},
                    "builds": [],
                }
            )
        for si in range(2):
            for slot in GEAR_SLOTS:
                template_items.append(_make_augmented_item(f"sp{si}-{slot}", gear=slot))
        shared_cfg = RuntimeConfig.from_env(saves_dir=ROOT_DIR / "tests_mcp")

        def _fresh_service() -> tuple[FribbelsService, PropertyFakeBackendClient]:
            backend = PropertyFakeBackendClient(template_heroes, template_items)
            svc = FribbelsService(shared_cfg, catalog=self.catalog, backend=backend)
            return svc, backend

        def gen_ops(rng: random.Random) -> list[dict[str, Any]]:
            n_ops = rng.randint(6, 12)
            ops: list[dict[str, Any]] = []
            for _ in range(n_ops):
                kind = rng.choices(["apply", "rollback", "save_build"], weights=[72, 18, 10])[0]
                h_idx = rng.randrange(len(hero_specs))
                hero_ref = rng.choice([hero_specs[h_idx][1], hero_specs[h_idx][2]])
                if kind == "apply":
                    k_slots = rng.randint(1, 6)
                    chosen_slots = rng.sample(GEAR_SLOTS, k=k_slots)
                    chosen_ids = [rng.choice(all_item_ids_by_slot[s]) for s in chosen_slots]
                    allow_steal = rng.choice([False, True])
                    prot_cnt = rng.choice([0, 1, 2])
                    prot_indices = rng.sample(range(len(hero_specs)), k=prot_cnt)
                    prot_refs = [rng.choice([hero_specs[pi][1], hero_specs[pi][2]]) for pi in prot_indices]
                    ops.append(
                        {
                            "kind": "apply",
                            "hero_id": hero_specs[h_idx][0],
                            "hero_ref": hero_ref,
                            "item_ids": chosen_ids,
                            "allow_steal": allow_steal,
                            "protected_ids": [hero_specs[pi][0] for pi in prot_indices],
                            "protected_refs": prot_refs,
                        }
                    )
                elif kind == "rollback":
                    ops.append(
                        {
                            "kind": "rollback",
                            "by_hero": rng.choice([True, False]),
                            "hero_ref": hero_ref,
                        }
                    )
                else:
                    ops.append({"kind": "save_build", "hero_id": hero_specs[h_idx][0], "hero_ref": hero_ref})
            return ops

        def shrink_op(op: dict[str, Any]) -> Iterable[dict[str, Any]]:
            if op["kind"] == "apply":
                if len(op["item_ids"]) > 1:
                    for sub_ids in shrink_list_ddmin(op["item_ids"], min_len=1):
                        c = copy.deepcopy(op)
                        c["item_ids"] = sub_ids
                        yield c
                if op["allow_steal"]:
                    c = copy.deepcopy(op)
                    c["allow_steal"] = False
                    yield c
                if op["protected_refs"]:
                    c = copy.deepcopy(op)
                    c["protected_refs"] = []
                    c["protected_ids"] = []
                    yield c

        def shrink_ops(ops: list[dict[str, Any]]) -> Iterable[list[dict[str, Any]]]:
            yield from shrink_list_ddmin(ops, elem_shrink=shrink_op, min_len=1)

        def _snapshot_hero_equip(backend: PropertyFakeBackendClient) -> dict[str, set[str]]:
            return {
                str(h["id"]): {str(it["id"]) for it in (h.get("equipment") or {}).values() if isinstance(it, dict)}
                for h in backend.get_all_heroes()
            }

        def prop_ops(ops: list[dict[str, Any]]) -> None:
            svc, backend = _fresh_service()
            for step_idx, op in enumerate(ops):
                before_eq = _snapshot_hero_equip(backend)
                before_items = {str(it["id"]): it.get("equippedById") for it in backend.get_all_items()}

                if op["kind"] == "apply":
                    target_hid = op["hero_id"]
                    prot_ids = set(op["protected_ids"])
                    foreign_owners = {
                        str(before_items[iid])
                        for iid in op["item_ids"]
                        if before_items.get(iid) and str(before_items[iid]) != target_hid
                    }
                    hits_protected = bool(foreign_owners & prot_ids)
                    blocked_no_steal = bool(foreign_owners) and (not op["allow_steal"])

                    if blocked_no_steal or hits_protected:
                        with self.assertRaises(ValueError):
                            svc.apply_build(
                                action="apply",
                                hero=op["hero_ref"],
                                item_ids=op["item_ids"],
                                allow_steal=op["allow_steal"],
                                protected_heroes=op["protected_refs"],
                            )
                        # State MUST remain untouched on rejected apply
                        self.assertEqual(_snapshot_hero_equip(backend), before_eq)
                    else:
                        res = svc.apply_build(
                            action="apply",
                            hero=op["hero_ref"],
                            item_ids=op["item_ids"],
                            allow_steal=op["allow_steal"],
                            protected_heroes=op["protected_refs"],
                        )
                        self.assertTrue(res["ok"])
                        self.assertTrue(res["conflict_check"]["ok"])
                        # Protected heroes MUST NEVER lose any equipment even under allow_steal=True
                        after_eq = _snapshot_hero_equip(backend)
                        for pid in prot_ids:
                            if pid != target_hid:
                                self.assertEqual(
                                    after_eq[pid],
                                    before_eq[pid],
                                    f"Step {step_idx}: protected hero {pid} lost equipment!",
                                )
                elif op["kind"] == "rollback":
                    try:
                        rb = svc.apply_build(
                            action="rollback",
                            hero=op["hero_ref"] if op["by_hero"] else None,
                        )
                        self.assertTrue(rb["ok"])
                        self.assertTrue(rb["conflict_check"]["ok"])
                    except ValueError:
                        # Legitimate when no rollback snapshot exists yet (or none for that hero)
                        pass
                else:
                    if len(before_eq[op["hero_id"]]) < 6:
                        with self.assertRaises(ValueError):
                            svc.apply_build(action="save_build", hero=op["hero_ref"])
                    else:
                        sb = svc.apply_build(action="save_build", hero=op["hero_ref"])
                        self.assertTrue(sb["ok"])

                # Global zero-conflict invariant MUST hold after EVERY SINGLE STEP
                check = verify_global_zero_conflicts(backend.get_all_heroes(), backend.get_all_items())
                self.assertTrue(check["ok"], f"Step {step_idx} violated zero-conflict: {check}")
                self.assertEqual(check["duplicate_count"], 0)
                self.assertEqual(check["mismatch_count"], 0)

        forall(
            gen_ops,
            prop_ops,
            trials=120,
            seed=DEFAULT_SEED + 12,
            shrink=shrink_ops,
            label="P12-apply-build-zero-conflicts",
        )

    # ------------------------------------------------------------------
    # P13: `autosave.json` Never Silently Overwritten (Byte-Exact SHA-256)
    # ------------------------------------------------------------------
    def test_P13_autosave_never_silently_overwritten(self) -> None:
        """P13: `load_and_merge` and `apply_build` refuse overwriting `autosave.json` unless explicitly allowed; SHA-256 unchanged."""
        filename_variants = ("autosave.json", "AutoSave.json", "AUTOSAVE.JSON", "AutoSave.JSON")

        def gen(rng: random.Random) -> dict[str, Any]:
            depth = rng.randint(0, 2)
            subdirs = [f"dir_{rng.randint(0, 99)}" for _ in range(depth)]
            fname = rng.choice(filename_variants)
            sentinel = {
                "heroes": [],
                "items": [],
                "sentinel_nonce": f"keep-me-{rng.randrange(10**9):09d}",
                "padding": "x" * rng.randint(1, 64),
            }
            op_mode = rng.choice(["load_and_merge_default", "load_and_merge_explicit", "export_default", "export_explicit", "apply_export"])
            return {"subdirs": subdirs, "fname": fname, "sentinel": sentinel, "op_mode": op_mode}

        # Pre-build immutable fixture template once for fast 100-trial execution
        tpl_hero_items = [
            _make_augmented_item(f"src-{slot}", gear=slot, equipped_by_id="h1", equipped_by_name="Adventurer Ras")
            for slot in GEAR_SLOTS
        ]
        tpl_spare_items = [_make_augmented_item(f"sp-{slot}", gear=slot) for slot in GEAR_SLOTS]
        tpl_hero_obj = {
            "id": "h1",
            "name": "Adventurer Ras",
            "stars": 6,
            "rarity": 3,
            "attribute": "fire",
            "role": "knight",
            "spd": 220,
            "hp": 20000,
            "def": 1400,
            "atk": 1300,
            "score": 380,
            "sets": [0] * 24,
            "equipment": {it["gear"]: copy.deepcopy(it) for it in tpl_hero_items},
            "builds": [],
        }
        tpl_source_json = json.dumps({"heroes": [tpl_hero_obj], "items": tpl_hero_items + tpl_spare_items}, ensure_ascii=False)

        def prop(case: dict[str, Any]) -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target_dir = root
                for sd in case["subdirs"]:
                    target_dir = target_dir / sd
                target_dir.mkdir(parents=True, exist_ok=True)
                autosave_path = target_dir / case["fname"]
                raw_bytes = json.dumps(case["sentinel"], ensure_ascii=False, indent=2).encode("utf-8")
                autosave_path.write_bytes(raw_bytes)
                before_sha = hashlib.sha256(autosave_path.read_bytes()).hexdigest()

                source_save = root / "source_save.json"
                source_save.write_text(tpl_source_json, encoding="utf-8")

                backend = PropertyFakeBackendClient([tpl_hero_obj], tpl_hero_items + tpl_spare_items)
                cfg = RuntimeConfig.from_env(saves_dir=root)
                svc = FribbelsService(cfg, catalog=self.catalog, backend=backend)

                op_mode = case["op_mode"]
                with self.assertRaisesRegex(ValueError, "autosave.json"):
                    if op_mode == "load_and_merge_default":
                        svc.load_and_merge(save_path=str(source_save), output_path=str(autosave_path))
                    elif op_mode == "load_and_merge_explicit":
                        svc.load_and_merge(
                            save_path=str(source_save),
                            output_path=str(autosave_path),
                            allow_overwrite_autosave=False,
                        )
                    elif op_mode == "export_default":
                        svc.apply_build(action="export", output_path=str(autosave_path))
                    elif op_mode == "export_explicit":
                        svc.apply_build(action="export", output_path=str(autosave_path), allow_overwrite_autosave=False)
                    else:
                        svc.apply_build(
                            action="apply",
                            hero="Adventurer Ras",
                            item_ids=[f"sp-{slot}" for slot in GEAR_SLOTS],
                            output_path=str(autosave_path),
                        )

                after_sha = hashlib.sha256(autosave_path.read_bytes()).hexdigest()
                self.assertEqual(after_sha, before_sha, "autosave.json bytes were modified despite rejection!")

        forall(
            gen,
            prop,
            trials=100,
            seed=DEFAULT_SEED + 13,
            shrink=shrink_dict_keys({"subdirs": shrink_list_ddmin}),
            label="P13-autosave-never-silently-overwritten",
        )

    # ------------------------------------------------------------------
    # P14: Cross-Engine 0-Drift Parity with `weicoz-epic-seven/scripts/gear_eval.py`
    # ------------------------------------------------------------------
    def test_P14_cross_engine_zero_drift_with_gear_eval(self) -> None:
        """P14: 250+ diverse random items produce 100% identical results between local_mcp and gear_eval.py."""
        gear_eval_path = _locate_gear_eval_script()
        if gear_eval_path is None:
            self.skipTest(
                "weicoz-epic-seven/scripts/gear_eval.py not found (set E7_GEAR_EVAL_PATH to enable cross-engine parity check)"
            )

        gear_eval_mod = _load_external_gear_eval(gear_eval_path)
        ext_rules = gear_eval_mod.load_gear_rules(str(RULES_PATH))
        loc_rules = load_gear_rules(RULES_PATH)

        all_sets_pool = KNOWN_SETS + ("set_might", "set_weak", "set_future_parity")

        def gen(rng: random.Random) -> tuple[dict[str, Any], str, bool]:
            stage = rng.choice(ACCOUNT_STAGES)
            allow_spd_mod = rng.choice([False, True])
            kind = rng.choices(
                ["general", "esh1_lv78", "lv88_p0_single_flat", "k8_p15", "gaveleet_85_p15", "locked_l"],
                weights=[55, 8, 10, 10, 7, 10],
            )[0]

            if kind == "esh1_lv78":
                mtype, mval = rng.choice(tuple(ORIGIN_LV78_MAIN_SIGNATURES.items()))
                it = _gen_item(rng, levels=(56,), enhances=(15,), ranks=("Epic", "Heroic"), sets=all_sets_pool)
                it["code"] = f"esh1_parity_{rng.randint(1, 999)}"
                it["main"] = {"type": mtype, "value": mval}
                it["substats"] = [s for s in it["substats"] if s["type"] != mtype] or [{"type": "Speed", "value": 9, "rolls": 2}]
            elif kind == "lv88_p0_single_flat":
                it = _gen_item(
                    rng,
                    levels=(88,),
                    enhances=(0,),
                    ranks=("Epic",),
                    sets=all_sets_pool,
                    required_stats=[rng.choice(FLAT_SUB_LIST)],
                    allow_modified=False,
                )
            elif kind == "k8_p15":
                it = _gen_item(
                    rng,
                    levels=(85, 88, 90),
                    enhances=(15,),
                    ranks=("Epic", "Heroic"),
                    sets=all_sets_pool,
                    required_stats=["CriticalHitDamagePercent"],
                )
                if it["main"]["type"] == "CriticalHitDamagePercent":
                    it["main"] = {"type": "HealthPercent", "value": 60}
                cd_sub = next((s for s in it["substats"] if s["type"] == "CriticalHitDamagePercent"), None)
                if cd_sub is not None:
                    cd_sub["value"] = rng.randint(28, 36)
                    cd_sub["rolls"] = 5
                else:
                    it["substats"][0] = {"type": "CriticalHitDamagePercent", "value": rng.randint(28, 36), "rolls": 5}
            elif kind == "gaveleet_85_p15":
                it = _gen_item(rng, levels=(85,), enhances=(15,), ranks=("Epic",), sets=all_sets_pool)
                it["name"] = "Gaveleet's Abyssal Blade"
            elif kind == "locked_l":
                it = _gen_item(rng, sets=all_sets_pool)
                it.pop("locked", None)
                it["l"] = rng.choice([True, False, 1, 0, "true", "false"])
            else:
                it = _gen_item(
                    rng,
                    levels=(45, 56, 70, 75, 78, 82, 84, 85, 88, 90),
                    enhances=(0, 3, 6, 9, 12, 15),
                    ranks=RANKS,
                    sets=all_sets_pool,
                    allow_modified=True,
                )
            return it, stage, allow_spd_mod

        def prop(case: tuple[dict[str, Any], str, bool]) -> None:
            item, stage, allow_spd_mod = case
            ext_prof = gear_eval_mod.AccountProfile.for_stage(stage, rules=ext_rules)
            ext_ev = gear_eval_mod.evaluate_piece(copy.deepcopy(item), profile=ext_prof, rules=ext_rules)
            loc_ev = evaluate_piece(copy.deepcopy(item), stage=stage, rules=loc_rules)

            compare_fields = (
                "verdict",
                "es",
                "gs",
                "spd",
                "effective_level",
                "locked",
                "scarcity",
                "account_stage",
                "reforged_gs",
                "reforged_es",
                "reforged_spd",
                "mod_potential",
            )
            for field in compare_fields:
                self.assertEqual(
                    loc_ev[field],
                    ext_ev[field],
                    f"Drift in field {field!r} (stage={stage}): local={loc_ev[field]!r} != gear_eval={ext_ev[field]!r}",
                )

            # Archetypes: both engines must trigger the exact same K1-K8 rule labels in identical order
            # (local_mcp appends parenthetical diagnostic detail after '（', while gear_eval keeps the base label)
            loc_k_labels = [a.split("（", 1)[0] for a in loc_ev["archetypes"]]
            ext_k_labels = [a.split("（", 1)[0] for a in ext_ev["archetypes"]]
            self.assertEqual(
                loc_k_labels,
                ext_k_labels,
                f"Drift in K1-K8 archetypes (stage={stage}): local={loc_ev['archetypes']!r} != gear_eval={ext_ev['archetypes']!r}",
            )

            # Direct recommend_mod_gem parity (including allow_speed_target toggle)
            ext_mod = gear_eval_mod.recommend_mod_gem(copy.deepcopy(item), rules=ext_rules, allow_speed_target=allow_spd_mod)
            loc_mod = recommend_mod_gem(copy.deepcopy(item), rules=loc_rules, allow_speed_target=allow_spd_mod)
            self.assertEqual(loc_mod, ext_mod, f"Drift in recommend_mod_gem(allow_speed_target={allow_spd_mod})")

        forall(
            gen,
            prop,
            trials=250,
            seed=DEFAULT_SEED + 14,
            shrink=shrink_tuple(shrink_item, None, None),
            label="P14-cross-engine-zero-drift",
        )


if __name__ == "__main__":
    unittest.main()
