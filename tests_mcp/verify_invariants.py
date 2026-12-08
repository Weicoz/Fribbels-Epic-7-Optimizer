#!/usr/bin/env python3
"""Formal invariant verifier and bounded counterexample finder for Fribbels-Epic-7-Optimizer (`local_mcp/`).

Zero external dependencies (Python 3.10+ standard library only).
Combines finite-domain exhaustive proofs, deterministic bounded counterexample search,
and deterministic counterexample shrinking across 11 core invariants (INV-01 .. INV-11).

Exit code:
  0  iff all non-skipped invariants are PROVED
  1  if any invariant produces a COUNTEREXAMPLE
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import math
import os
import random
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from local_mcp import augmenter as aug  # noqa: E402
from local_mcp import evaluator as ev  # noqa: E402
from local_mcp.config import RuntimeConfig, detect_saves_dir  # noqa: E402
from local_mcp.i18n import GEAR_SLOTS, GameCatalog  # noqa: E402
from local_mcp.service import FribbelsService, verify_global_zero_conflicts  # noqa: E402

ALL_STATS: tuple[str, ...] = (
    "AttackPercent",
    "HealthPercent",
    "DefensePercent",
    "CriticalHitChancePercent",
    "CriticalHitDamagePercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
    "Speed",
    "Attack",
    "Health",
    "Defense",
)

SLOT_MAINS: dict[str, tuple[str, ...]] = {
    "Weapon": ("Attack",),
    "Helmet": ("Health",),
    "Armor": ("Defense",),
    "Necklace": (
        "AttackPercent",
        "HealthPercent",
        "DefensePercent",
        "CriticalHitChancePercent",
        "CriticalHitDamagePercent",
        "Attack",
        "Health",
        "Defense",
    ),
    "Ring": (
        "AttackPercent",
        "HealthPercent",
        "DefensePercent",
        "EffectivenessPercent",
        "EffectResistancePercent",
        "Attack",
        "Health",
        "Defense",
    ),
    "Boots": (
        "Speed",
        "AttackPercent",
        "HealthPercent",
        "DefensePercent",
        "Attack",
        "Health",
        "Defense",
    ),
}

SLOT_FORBIDDEN: dict[str, set[str]] = {
    "Weapon": {"Defense", "DefensePercent"},
    "Armor": {"Attack", "AttackPercent"},
}

LEVELS_ALL: tuple[int, ...] = (56, 70, 78, 84, 85, 88, 90)
ENHANCES_STAGE: tuple[int, ...] = (0, 3, 6, 9, 12, 15)
STAGES: tuple[str, ...] = ("early", "mid_late", "endgame")


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _item_spd(item: dict[str, Any]) -> int:
    return int(round(sum(float(s.get("value") or 0) for s in (item.get("substats") or []) if s.get("type") == "Speed")))


def _verdict_rank(verdict: str) -> int:
    """Total order on verdict tiers: ❌(0) < ⚠️(1) < 💎(2) < ✅(3) < 🔥(4)."""
    if verdict.startswith("❌"):
        return 0
    if verdict.startswith("⚠️"):
        return 1
    if verdict.startswith("💎"):
        return 2
    if verdict.startswith("✅"):
        return 3
    if verdict.startswith("🔥"):
        return 4
    return 1


def _rand_stat_val(rng: random.Random, stype: str, rolls: int, lv: int) -> int:
    hi_88 = lv >= 88
    ranges: dict[str, tuple[int, int]] = {
        "AttackPercent": (4, 9 if hi_88 else 8),
        "HealthPercent": (4, 9 if hi_88 else 8),
        "DefensePercent": (4, 9 if hi_88 else 8),
        "EffectivenessPercent": (4, 9 if hi_88 else 8),
        "EffectResistancePercent": (4, 9 if hi_88 else 8),
        "CriticalHitChancePercent": (3, 6 if hi_88 else 5),
        "CriticalHitDamagePercent": (4, 8 if hi_88 else 7),
        "Speed": (2, 5 if hi_88 else 4),
        "Attack": (30, 50 if hi_88 else 47),
        "Health": (150, 230 if hi_88 else 210),
        "Defense": (25, 38 if hi_88 else 35),
    }
    lo, hi = ranges[stype]
    return sum(rng.randint(lo, hi) for _ in range(rolls))


def gen_valid_item(
    rng: random.Random,
    *,
    known_sets: tuple[str, ...],
    level: int | None = None,
    rank: str | None = None,
    enhance: int | None = None,
    gear: str | None = None,
    set_name: str | None = None,
    require_speed_sub: bool = False,
    allow_modified: bool = True,
    with_rolls: bool | None = None,
    item_id: str | None = None,
) -> dict[str, Any]:
    lv = level if level is not None else rng.choice((70, 78, 84, 85, 85, 85, 88, 90))
    rk = rank if rank is not None else rng.choice(("Epic", "Epic", "Epic", "Heroic", "Heroic", "Rare"))
    enh = enhance if enhance is not None else rng.choice(ENHANCES_STAGE)
    gr = gear if gear is not None else rng.choice(ev.ALL_SLOTS)
    sn = set_name if set_name is not None else (rng.choice(known_sets) if rng.random() < 0.92 else "FutureUnknownSet")

    mains = SLOT_MAINS[gr]
    if require_speed_sub and gr == "Boots":
        mains = tuple(m for m in mains if m != "Speed")
    mtype = rng.choice(mains)
    mval = 45 if mtype == "Speed" else (65 if "Percent" in mtype else 525)

    forb = SLOT_FORBIDDEN.get(gr, set())
    pool = [st for st in ALL_STATS if st != mtype and st not in forb]
    sub_cnt = 4 if (rk == "Epic" or enh >= 12) else (3 if rk == "Heroic" else rng.randint(1, 3))
    sub_cnt = min(sub_cnt, len(pool))
    chosen: list[str] = []
    if require_speed_sub and "Speed" in pool:
        chosen.append("Speed")
    rem = [st for st in pool if st not in chosen]
    chosen.extend(rng.sample(rem, sub_cnt - len(chosen)))
    rng.shuffle(chosen)

    extra_rolls = enh // 3 if rk == "Epic" else max(0, (enh // 3) - (1 if enh >= 12 else 0))
    roll_counts = [1] * len(chosen)
    for _ in range(extra_rolls):
        roll_counts[rng.randrange(len(chosen))] += 1

    use_rolls = (rng.random() < 0.65) if with_rolls is None else with_rolls
    mod_idx = rng.randrange(len(chosen)) if (allow_modified and enh >= 15 and rng.random() < 0.25) else -1
    subs: list[dict[str, Any]] = []
    for i, (st, rc) in enumerate(zip(chosen, roll_counts)):
        sub: dict[str, Any] = {"type": st, "value": _rand_stat_val(rng, st, rc, lv)}
        if use_rolls:
            sub["rolls"] = rc
        if i == mod_idx:
            sub["modified"] = True
        subs.append(sub)

    it: dict[str, Any] = {
        "level": lv,
        "rank": rk,
        "enhance": enh,
        "set": sn,
        "gear": gr,
        "main": {"type": mtype, "value": mval},
        "substats": subs,
    }
    if item_id is not None:
        it["id"] = item_id
    return it


def shrink_item(item: dict[str, Any], predicate: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """Deterministic counterexample shrinker for gear dicts."""
    cur = copy.deepcopy(item)
    changed = True
    iters = 0
    while changed and iters < 200:
        changed = False
        iters += 1
        for k in ("locked", "l", "code", "name", "id"):
            if k in cur:
                cand = copy.deepcopy(cur)
                del cand[k]
                if predicate(cand):
                    cur = cand
                    changed = True
        for i in range(len(cur.get("substats") or [])):
            sub = cur["substats"][i]
            if "rolls" in sub:
                cand = copy.deepcopy(cur)
                del cand["substats"][i]["rolls"]
                if predicate(cand):
                    cur = cand
                    changed = True
                    sub = cur["substats"][i]
            if sub.get("modified"):
                cand = copy.deepcopy(cur)
                del cand["substats"][i]["modified"]
                if predicate(cand):
                    cur = cand
                    changed = True
                    sub = cur["substats"][i]
            val = int(round(float(sub.get("value") or 0)))
            for target in (1, max(1, val // 2), max(1, val - 1)):
                if 1 <= target < val:
                    cand = copy.deepcopy(cur)
                    cand["substats"][i]["value"] = target
                    if predicate(cand):
                        cur = cand
                        changed = True
                        break
    return cur


def discover_live_export(explicit_path: str = "") -> Path | None:
    """Dynamically discover a live-export JSON without hardcoding user-specific paths."""
    if explicit_path and explicit_path.strip():
        p = Path(explicit_path).expanduser()
        return p if p.is_file() else None
    env_p = os.environ.get("FRIBBELS_INVARIANT_LIVE_JSON", "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        return p if p.is_file() else None
    sdir = detect_saves_dir()
    if not sdir.is_dir():
        return None
    candidates = sorted(
        (p for p in sdir.glob("*-live-export.json") if p.is_file() and not p.name.upper().startswith("BACKUP")),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    if not candidates:
        candidates = sorted(
            (p for p in sdir.glob("*-live-export.json") if p.is_file()),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
    return candidates[0] if candidates else None


def discover_skill_gear_eval() -> Path | None:
    """Dynamically locate sibling `weicoz-skills/skills/weicoz-epic-seven/scripts/gear_eval.py`."""
    env_p = os.environ.get("E7_GEAR_EVAL_PATH", "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        return p if p.is_file() else None
    sibling = REPO_ROOT.parent / "weicoz-skills" / "skills" / "weicoz-epic-seven" / "scripts" / "gear_eval.py"
    return sibling if sibling.is_file() else None


class InMemoryFribbelsBackend:
    """Faithful in-memory backend mirroring `HeroesRequestHandler.java` equip/unequip semantics."""

    def __init__(self, heroes: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
        self._heroes = copy.deepcopy(heroes)
        self._items = copy.deepcopy(items)
        self._managed_proc = None
        self.is_managed_running = False

    def is_alive(self, *, timeout: float = 1.5) -> bool:
        return True

    def ensure_running(self, *, auto_start: bool = True, startup_timeout: float = 25.0) -> dict[str, Any]:
        return {"running": True, "reused": True, "managed_pid": None}

    def in_progress(self) -> bool:
        return False

    def java_info(self) -> dict[str, Any]:
        return {"available": True, "path": "in-memory", "version": "1.8.0_sim", "is_64bit": True}

    def set_items(self, items: list[dict[str, Any]]) -> None:
        self._items = copy.deepcopy(items)

    def set_heroes(self, heroes: list[dict[str, Any]]) -> None:
        self._heroes = copy.deepcopy(heroes)

    def get_all_heroes(self, *, use_reforge_stats: bool = False) -> list[dict[str, Any]]:
        return copy.deepcopy(self._heroes)

    def get_all_items(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._items)

    def get_hero_by_id(self, hero_id: str, *, use_reforge_stats: bool = False) -> dict[str, Any]:
        hero = next(h for h in self._heroes if str(h["id"]) == str(hero_id))
        return {
            "hero": copy.deepcopy(hero),
            "baseStats": {"atk": 1200, "hp": 5000, "def": 600, "spd": 115, "cr": 15, "cd": 150, "eff": 0, "res": 0, "dac": 5},
        }

    def unequip_hero_by_id(self, hero_id: str) -> None:
        hero = next(h for h in self._heroes if str(h["id"]) == str(hero_id))
        for prev in list((hero.get("equipment") or {}).values()):
            if isinstance(prev, dict) and prev.get("id"):
                db_item = next((it for it in self._items if str(it["id"]) == str(prev["id"])), None)
                if db_item is not None:
                    db_item["equippedById"] = None
                    db_item["equippedByName"] = None
        hero["equipment"] = {}

    def equip_items_on_hero(
        self, hero_id: str, item_ids: list[str], *, use_reforge_stats: bool = False
    ) -> dict[str, Any]:
        hero = next(h for h in self._heroes if str(h["id"]) == str(hero_id))
        hero.setdefault("equipment", {})
        for iid in item_ids:
            item = next(it for it in self._items if str(it["id"]) == str(iid))
            prev_owner = item.get("equippedById")
            if prev_owner and str(prev_owner) != str(hero_id):
                old_h = next((h for h in self._heroes if str(h["id"]) == str(prev_owner)), None)
                if old_h is not None:
                    old_eq = old_h.get("equipment") or {}
                    if isinstance(old_eq.get(item["gear"]), dict) and str(old_eq[item["gear"]].get("id")) == str(iid):
                        old_eq.pop(item["gear"], None)
            existing_slot = hero["equipment"].get(item["gear"])
            if isinstance(existing_slot, dict) and existing_slot.get("id") and str(existing_slot["id"]) != str(iid):
                old_slot_item = next((it for it in self._items if str(it["id"]) == str(existing_slot["id"])), None)
                if old_slot_item is not None:
                    old_slot_item["equippedById"] = None
                    old_slot_item["equippedByName"] = None
            item["equippedById"] = str(hero_id)
            item["equippedByName"] = hero["name"]
            hero["equipment"][item["gear"]] = copy.deepcopy(item)
        hero["score"] = sum(int(it.get("wss") or 0) for it in hero["equipment"].values())
        return {"hero": copy.deepcopy(hero)}

    def add_build(self, hero_id: str, build: dict[str, Any]) -> None:
        hero = next(h for h in self._heroes if str(h["id"]) == str(hero_id))
        hero.setdefault("builds", []).append(copy.deepcopy(build))


def _make_backend_fixture(
    rng: random.Random,
    *,
    num_heroes: int = 5,
    extra_per_slot: int = 4,
    partial_equip: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    hero_names = ("Adventurer Ras", "New Moon Luna", "Arbiter Vildred", "Briar Witch Iseria", "Ocean Breeze Luluca")
    heroes: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for h_idx in range(num_heroes):
        hid = f"hero-{h_idx}"
        hname = hero_names[h_idx % len(hero_names)]
        eq_map: dict[str, dict[str, Any]] = {}
        for slot in GEAR_SLOTS:
            equip_this = (rng.random() < 0.65) if partial_equip else True
            iid = f"h{h_idx}-{slot}"
            it = aug.augment_item(
                {
                    "id": iid,
                    "ingameId": iid,
                    "gear": slot,
                    "set": "SpeedSet",
                    "rank": "Epic",
                    "level": 85,
                    "enhance": 15,
                    "main": {"type": SLOT_MAINS[slot][0], "value": 500},
                    "substats": [
                        {"type": "Speed", "value": 10, "rolls": 3},
                        {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                        {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
                        {"type": "AttackPercent", "value": 8, "rolls": 1},
                    ],
                    "equippedById": hid if equip_this else None,
                    "equippedByName": hname if equip_this else None,
                }
            )
            items.append(it)
            if equip_this:
                eq_map[slot] = copy.deepcopy(it)
        heroes.append(
            {
                "id": hid,
                "name": hname,
                "stars": 6,
                "rarity": 5,
                "attribute": "light",
                "role": "knight",
                "spd": 240,
                "hp": 18000,
                "def": 1200,
                "atk": 2200,
                "score": 380,
                "sets": [0] * 24,
                "equipment": eq_map,
                "builds": [],
            }
        )
    for e_idx in range(extra_per_slot):
        for slot in GEAR_SLOTS:
            iid = f"spare-{e_idx}-{slot}"
            items.append(
                aug.augment_item(
                    {
                        "id": iid,
                        "ingameId": iid,
                        "gear": slot,
                        "set": "PenetrationSet",
                        "rank": "Epic",
                        "level": 85,
                        "enhance": 15,
                        "main": {"type": SLOT_MAINS[slot][0], "value": 500},
                        "substats": [{"type": "Speed", "value": 14, "rolls": 3}],
                        "equippedById": None,
                        "equippedByName": None,
                    }
                )
            )
    return heroes, items


def _snapshot_equipment_state(backend: InMemoryFribbelsBackend) -> tuple[dict[str, dict[str, str]], dict[str, tuple[Any, Any]]]:
    heroes_eq = {
        str(h["id"]): {slot: str(it["id"]) for slot, it in sorted((h.get("equipment") or {}).items()) if isinstance(it, dict) and it.get("id")}
        for h in backend.get_all_heroes()
    }
    items_owner = {
        str(it["id"]): (it.get("equippedById"), it.get("equippedByName"))
        for it in backend.get_all_items()
    }
    return heroes_eq, items_owner


# ---------------------------------------------------------------------------
# Individual Invariant Verifiers (INV-01 .. INV-11)
# ---------------------------------------------------------------------------


def verify_inv01(rng: random.Random, rules: dict[str, Any], known_sets: tuple[str, ...], rand_n: int) -> dict[str, Any]:
    """INV-01: GS & ES Monotonicity under substat value -> value + 1."""
    t0 = time.perf_counter()
    ce = None
    checked = 0

    w_pos = all(float(v) > 0 for v in rules["substat_gs_weights"].values())
    d_pos = all(float(v) > 0 for v in rules["flat_gs_divisors"].values())
    if not (w_pos and d_pos):
        ce = {"reason": "non_positive_weight_or_divisor"}

    boundary_vals = (0, 1, 3, 4, 5, 7, 8, 11, 14, 20, 35, 47, 100, 210, 300)
    if ce is None:
        for st in ALL_STATS:
            for lv in LEVELS_ALL:
                for enh in ENHANCES_STAGE:
                    for val in boundary_vals:
                        it0 = {"level": lv, "rank": "Epic", "enhance": enh, "gear": "Weapon", "main": {"type": "Attack", "value": 500}, "substats": [{"type": st, "value": val}]}
                        it1 = {"level": lv, "rank": "Epic", "enhance": enh, "gear": "Weapon", "main": {"type": "Attack", "value": 500}, "substats": [{"type": st, "value": val + 1}]}
                        gs0, gs1 = ev.calc_gs(it0, rules=rules), ev.calc_gs(it1, rules=rules)
                        es0, es1 = ev.estimate_ingame_es(it0, rules=rules), ev.estimate_ingame_es(it1, rules=rules)
                        checked += 1
                        if gs1 < gs0 or es1 < es0:
                            ce = {"scope": "exhaustive_single", "stat": st, "level": lv, "enhance": enh, "value": val, "gs": [gs0, gs1], "es": [es0, es1]}
                            break
                        if lv == 85 and enh == 15:
                            res0 = ev.estimate_ingame_es(it0, use_reforged=True, rules=rules)
                            res1 = ev.estimate_ingame_es(it1, use_reforged=True, rules=rules)
                            if res1 < res0:
                                ce = {"scope": "exhaustive_reforged", "stat": st, "value": val, "ref_es": [res0, res1]}
                                break
                    if ce:
                        break
                if ce:
                    break
            if ce:
                break

    if ce is None:
        for _ in range(rand_n):
            it = gen_valid_item(rng, known_sets=known_sets)
            gs0 = ev.calc_gs(it, rules=rules)
            es0 = ev.estimate_ingame_es(it, rules=rules)
            for idx in range(len(it["substats"])):
                it2 = copy.deepcopy(it)
                it2["substats"][idx]["value"] += 1
                gs1 = ev.calc_gs(it2, rules=rules)
                es1 = ev.estimate_ingame_es(it2, rules=rules)
                checked += 1
                if gs1 < gs0 or es1 < es0:
                    ce = {"scope": "random_multi", "item": it, "sub_index": idx, "gs": [gs0, gs1], "es": [es0, es1]}
                    break
            if ce:
                break

    return {
        "id": "INV-01",
        "name": "装备评分单调性 (GS & ES Monotonicity)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": "代数正权校验 + 11词条×7等级×6阶段×15边界穷举 + 随机多副词条样本",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "全 11 词条权重/除数严格为正，单/多副词条 value->value+1 时 calc_gs 与 estimate_ingame_es(含Lv85+15重铸视角)均严格单调非降。",
        "counterexample": ce,
    }


def verify_inv02(
    rng: random.Random,
    rules: dict[str, Any],
    profiles: dict[str, dict[str, Any]],
    known_sets: tuple[str, ...],
    rand_n: int,
) -> dict[str, Any]:
    """INV-02: Speed + 1 Non-Degradation on rank(verdict)."""
    t0 = time.perf_counter()
    ce = None
    checked = 0

    # 1. Targeted critical boundary sweep across slots, ranks, levels, enhances, speed thresholds, with/without rolls
    crit_spds = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17)
    for gr in ev.ALL_SLOTS:
        mtype = "AttackPercent" if gr in ("Necklace", "Ring", "Boots") else SLOT_MAINS[gr][0]
        for rk in ("Epic", "Heroic"):
            for lv in (78, 84, 85, 88, 90):
                for enh in ENHANCES_STAGE:
                    for spd_v in crit_spds:
                        for with_rolls in (False, True):
                            subs = [
                                {"type": "Speed", "value": spd_v},
                                {"type": "CriticalHitChancePercent", "value": 8},
                                {"type": "CriticalHitDamagePercent", "value": 12},
                            ]
                            if rk == "Epic" or enh >= 12:
                                subs.append({"type": "Health", "value": 180})
                            if with_rolls:
                                for s in subs:
                                    s["rolls"] = 1
                            it = {
                                "level": lv,
                                "rank": rk,
                                "enhance": enh,
                                "set": "SpeedSet",
                                "gear": gr,
                                "main": {"type": mtype, "value": 65},
                                "substats": subs,
                            }
                            prof = profiles["mid_late"]
                            r0 = ev.evaluate_piece(it, profile=prof, rules=rules)
                            it2 = copy.deepcopy(it)
                            it2["substats"][0]["value"] += 1
                            r1 = ev.evaluate_piece(it2, profile=prof, rules=rules)
                            checked += 1
                            if _verdict_rank(r1["verdict"]) < _verdict_rank(r0["verdict"]):
                                ce = {
                                    "scope": "boundary_sweep",
                                    "stage": "mid_late",
                                    "item": it,
                                    "before": r0["verdict"],
                                    "after": r1["verdict"],
                                }
                                break
                        if ce:
                            break
                    if ce:
                        break
                if ce:
                    break
            if ce:
                break
        if ce:
            break

    # 2. Adversarial randomized fuzzing covering all stages, flat_right, conflicts, scarce/unknown sets, modified slots
    if ce is None:
        for _ in range(rand_n):
            stage = rng.choice(STAGES)
            prof = profiles[stage]
            it = gen_valid_item(rng, known_sets=known_sets, require_speed_sub=True)
            r0 = ev.evaluate_piece(it, profile=prof, rules=rules)
            it2 = copy.deepcopy(it)
            for s in it2["substats"]:
                if s["type"] == "Speed":
                    s["value"] += 1
                    break
            r1 = ev.evaluate_piece(it2, profile=prof, rules=rules)
            checked += 1
            if _verdict_rank(r1["verdict"]) < _verdict_rank(r0["verdict"]):
                def _fails(cand: dict[str, Any]) -> bool:
                    c0 = ev.evaluate_piece(cand, profile=prof, rules=rules)
                    c2 = copy.deepcopy(cand)
                    for sub in c2["substats"]:
                        if sub["type"] == "Speed":
                            sub["value"] += 1
                            break
                    c1 = ev.evaluate_piece(c2, profile=prof, rules=rules)
                    return _verdict_rank(c1["verdict"]) < _verdict_rank(c0["verdict"])

                shrunk = shrink_item(it, _fails)
                s0 = ev.evaluate_piece(shrunk, profile=prof, rules=rules)
                s2 = copy.deepcopy(shrunk)
                for sub in s2["substats"]:
                    if sub["type"] == "Speed":
                        sub["value"] += 1
                        break
                s1 = ev.evaluate_piece(s2, profile=prof, rules=rules)
                ce = {
                    "scope": "random_shrunk",
                    "stage": stage,
                    "item": shrunk,
                    "before": s0["verdict"],
                    "after": s1["verdict"],
                }
                break

    return {
        "id": "INV-02",
        "name": "速度+1 非退化性 (Speed+1 Non-Degradation)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": "全6部位×红/紫×5等级×6阶段×17速度边界×显/隐跳数网格穷举 + 三档对抗随机采样",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "在全阶序 ❌(0) < ⚠️(1) < 💎(2) < ✅(3) < 🔥(4) 下，任意非鞋/鞋子 Speed 副词条 +1 均不发生档位退化。",
        "counterexample": ce,
    }


def verify_inv03(rng: random.Random, rules: dict[str, Any], known_sets: tuple[str, ...], rand_n: int) -> dict[str, Any]:
    """INV-03: Reforge Non-Degradation & table parity with augmenter._reforge_delta."""
    t0 = time.perf_counter()
    ce = None
    checked = 0

    gains_tbl = rules["reforge_lv90_gains"]
    # 1. Exhaustive 11 stats x rolls 1..6 table parity & non-degradation
    for st in ALL_STATS:
        for r in range(1, 7):
            checked += 1
            rule_gain = int(gains_tbl[st][str(r)])
            aug_gain = int(aug._reforge_delta(st, r))
            if rule_gain != aug_gain or rule_gain < 0:
                ce = {"scope": "table_parity", "stat": st, "rolls": r, "rule_gain": rule_gain, "augmenter_delta": aug_gain}
                break
            # Also verify MOD_VALUES parity for greater gems (reforged & unreforged)
            for tier_key, rule_key in (("reforged", "reforged_greater_ranges"), ("unreforged", "unreforged_greater_ranges")):
                aug_pair = list(aug.MOD_VALUES[tier_key]["greater"][st][r - 1])
                rule_pair = list(rules["mod_gem"][rule_key][st][str(r)])
                if aug_pair != rule_pair:
                    ce = {"scope": "mod_gem_table_parity", "tier": tier_key, "stat": st, "rolls": r, "rule": rule_pair, "augmenter": aug_pair}
                    break
            if ce:
                break
            it = {
                "level": 85,
                "rank": "Epic",
                "enhance": 15,
                "set": "SpeedSet",
                "gear": "Weapon",
                "main": {"type": "Attack", "value": 500},
                "substats": [{"type": st, "value": max(1, r * 4), "rolls": r}],
            }
            gs = ev.calc_gs(it, rules=rules)
            es = ev.estimate_ingame_es(it, rules=rules)
            spd = _item_spd(it)
            rgs, res, rspd = ev.estimate_reforged_lv90(it, rules=rules)
            if rgs < gs or res < es or rspd < spd:
                ce = {"scope": "exhaustive_single", "stat": st, "rolls": r, "before": [gs, es, spd], "after": [rgs, res, rspd]}
                break
        if ce:
            break

    # 2. Random Lv85+15 items (explicit & inferred rolls, plus non-reforgeable edge cases)
    if ce is None:
        for _ in range(rand_n):
            lv = rng.choice((85, 85, 85, 85, 88, 90))
            it = gen_valid_item(rng, known_sets=known_sets, level=lv, enhance=15)
            if rng.random() < 0.05:
                it["name"] = "Gaveleet's Blade"
            gs = ev.calc_gs(it, rules=rules)
            es = ev.estimate_ingame_es(it, rules=rules)
            spd = _item_spd(it)
            rgs, res, rspd = ev.estimate_reforged_lv90(it, rules=rules)
            checked += 1
            if rgs < gs or res < es or rspd < spd:
                ce = {"scope": "random_lv85_p15", "item": it, "before": [gs, es, spd], "after": [rgs, res, rspd]}
                break

    return {
        "id": "INV-03",
        "name": "重铸非退化性及增量表一致 (Reforge Non-Degradation)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": "11词条×rolls(1..6)全表穷举与 augmenter._reforge_delta/MOD_VALUES 一致性核验 + 随机Lv85+15样本",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "reforge_lv90_gains 与 augmenter._reforge_delta 66/66 精确一致且非负，全部重铸样本满足 ref_gs>=gs、ref_es>=es、ref_spd>=spd。",
        "counterexample": ce,
    }


def verify_inv04(rng: random.Random, rules: dict[str, Any], known_sets: tuple[str, ...], rand_n: int) -> dict[str, Any]:
    """INV-04: Mod Gem Structural Soundness & Net Gain Thresholds."""
    t0 = time.perf_counter()
    ce = None
    checked = 0

    mg = rules["mod_gem"]
    min_eff_gain = float(mg["min_effective_gs_gain"])
    min_net_delta = float(mg["min_net_total_gs_delta"])
    min_remod_delta = float(mg["min_remod_net_total_gs_delta"])

    # 1. Evaluator recommend_mod_gem across randomized Lv85/88/90, +9/+12/+15 items
    for _ in range(rand_n):
        it = gen_valid_item(
            rng,
            known_sets=known_sets,
            level=rng.choice((85, 88, 90)),
            rank=rng.choice(("Epic", "Heroic")),
            enhance=rng.choice((9, 12, 15)),
            allow_modified=True,
        )
        mp = ev.recommend_mod_gem(it, rules=rules)
        checked += 1
        tgt = mp.get("target_stat", "")
        src = mp.get("source_stat", "")
        src_idx = mp.get("source_index")
        mtype = it["main"]["type"]
        forb = SLOT_FORBIDDEN.get(it["gear"], set())
        sub_types = [s["type"] for s in it["substats"]]
        other_types = [s["type"] for i, s in enumerate(it["substats"]) if i != src_idx]
        locked_mod = bool(mp.get("locked_to_modified_slot"))

        # Numerical finiteness & exact identity
        nums = (
            mp["pre_mod_effective_gs"],
            mp["post_mod_effective_gs"],
            mp["effective_gs_gain"],
            mp["pre_mod_total_gs"],
            mp["post_mod_total_gs"],
            mp["net_total_gs_delta"],
            mp["post_mod_reforged_es"],
        )
        if any(not math.isfinite(float(x)) for x in nums):
            ce = {"reason": "non_finite_metric", "item": it, "mod": mp}
            break
        if round(mp["post_mod_effective_gs"] - mp["pre_mod_effective_gs"], 1) != mp["effective_gs_gain"]:
            ce = {"reason": "eff_gain_arithmetic_mismatch", "item": it, "mod": mp}
            break
        if round(mp["pre_mod_total_gs"] + mp["net_total_gs_delta"], 1) != mp["post_mod_total_gs"]:
            ce = {"reason": "total_gs_arithmetic_mismatch", "item": it, "mod": mp}
            break

        bad = None
        if mp["recommended"]:
            if tgt == mtype:
                bad = "target_equals_main"
            elif tgt in other_types or ((not locked_mod) and tgt in sub_types):
                bad = "target_duplicates_substat"
            elif tgt in forb:
                bad = "target_forbidden_for_slot"
            elif src == "Speed" or tgt == "Speed":
                bad = "speed_mod_violation"
            elif float(mp["effective_gs_gain"]) < min_eff_gain:
                bad = f"effective_gs_gain_below_threshold:{mp['effective_gs_gain']}<{min_eff_gain}"
            elif float(mp["net_total_gs_delta"]) < min_net_delta:
                bad = f"net_total_gs_delta_below_threshold:{mp['net_total_gs_delta']}<{min_net_delta}"
            elif locked_mod and float(mp["net_total_gs_delta"]) < min_remod_delta:
                bad = f"remod_net_delta_below_threshold:{mp['net_total_gs_delta']}<{min_remod_delta}"
        elif tgt:
            if tgt == mtype or tgt in other_types or tgt in forb or tgt == "Speed":
                bad = f"non_recommended_plan_illegal:{tgt}"
        if bad:
            ce = {"scope": "evaluator.recommend_mod_gem", "reason": bad, "item": it, "mod": mp}
            break

    # 2. Augmenter apply_substat_mods structural legality sweep across all 6 slots
    if ce is None:
        for _ in range(min(300, rand_n)):
            raw_it = gen_valid_item(
                rng,
                known_sets=known_sets,
                level=rng.choice((85, 88, 90)),
                rank="Epic",
                enhance=15,
                allow_modified=True,
                item_id="mod-test",
            )
            aug_it = aug.augment_item(copy.deepcopy(raw_it))
            keep_stats = [st for st in ALL_STATS if st != "Speed"]
            discard_stats = list(ALL_STATS)
            modded_list = aug.apply_substat_mods(
                [aug_it],
                keep_stats=keep_stats,
                discard_stats=discard_stats,
                ignore_stats=["Speed"],
                limit_rolls=2,
            )
            mtype = aug_it["main"]["type"]
            forb = SLOT_FORBIDDEN.get(aug_it["gear"], set())
            for cand in modded_list:
                mod_meta = cand.get("mod")
                if not mod_meta:
                    continue
                checked += 1
                repl = mod_meta["type"]
                orig = mod_meta["originalType"]
                sub_types = [s["type"] for s in cand["substats"]]
                if (
                    repl == mtype
                    or repl in forb
                    or orig == "Speed"
                    or repl == "Speed"
                    or len(set(sub_types)) != len(sub_types)
                ):
                    ce = {"scope": "augmenter.apply_substat_mods", "item": raw_it, "mod": mod_meta, "sub_types": sub_types}
                    break
            if ce:
                break

    return {
        "id": "INV-04",
        "name": "变换石结构合法性与净收益门槛 (Mod Gem Soundness)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": "recommend_mod_gem 随机全覆盖 + augmenter.apply_substat_mods 结构门禁校验",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "绝不推荐重复主/副词条、武器防/盔甲攻禁区或洗入/洗出速度，且全部推荐方案满足有效GS/总GS净收益门槛与数值自洽。",
        "counterexample": ce,
    }


def verify_inv05(
    rng: random.Random,
    rules: dict[str, Any],
    profiles: dict[str, dict[str, Any]],
    known_sets: tuple[str, ...],
    rand_n: int,
    live_items: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """INV-05: Strict mutual exclusion between ❌ stop-loss and mod_potential."""
    t0 = time.perf_counter()
    ce = None
    checked = 0

    def _check_piece(it: dict[str, Any], prof: dict[str, Any], scope: str) -> dict[str, Any] | None:
        res = ev.evaluate_piece(it, profile=prof, rules=rules)
        mp = res["mod_potential"]
        if res["verdict"].startswith("❌"):
            if mp.get("recommended") or mp.get("high_mod_potential") or str(mp.get("suggestion", "")).startswith("建议"):
                return {"scope": scope, "verdict": res["verdict"], "mod_potential": mp, "item": it}
        return None

    # 1. Random samples across all 3 account stages
    for _ in range(rand_n):
        stage = rng.choice(STAGES)
        it = gen_valid_item(rng, known_sets=known_sets)
        checked += 1
        ce = _check_piece(it, profiles[stage], f"random:{stage}")
        if ce:
            break

    # 2. Live inventory (e.g., 1,897 items) if available: both evaluate_piece & evaluate_enhance_and_reforge
    live_count = 0
    if ce is None and live_items:
        live_count = len(live_items)
        prof_live = ev.build_account_profile(live_items, rules=rules)
        for it in live_items:
            checked += 1
            ce = _check_piece(it, prof_live, "live_evaluate_piece")
            if ce:
                break
        if ce is None:
            catalog = GameCatalog(REPO_ROOT / "data")
            rep = ev.evaluate_enhance_and_reforge(live_items, catalog, top_n=len(live_items), rules=rules)
            mod_ids = {str(x.get("id")) for x in rep["mod_candidates_top"]}
            for bucket in ("enhance_stoploss_top", "plus15_retire_top"):
                for entry in rep[bucket]:
                    checked += 1
                    ma = entry.get("mod_advice") or {}
                    eid = str(entry.get("id"))
                    if ma.get("recommended") or ma.get("high_mod_potential") or str(ma.get("suggestion", "")).startswith("建议") or eid in mod_ids:
                        ce = {"scope": f"batch:{bucket}", "id": eid, "mod_advice": ma, "in_mod_top": eid in mod_ids}
                        break
                if ce:
                    break

    return {
        "id": "INV-05",
        "name": "止损与变换石潜能严格互斥 (Stop-Loss / Mod-Potential Exclusion)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": f"三档随机样本({rand_n}) + 实盘全量单件与批量审计({live_count}件)",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "所有 ❌ 止损/清退项均强制 recommended=False、high_mod_potential=False 且无“建议...”误导文案，并与变换石推荐榜严格不相交。",
        "counterexample": ce,
    }


def verify_inv06(rng: random.Random, steps: int = 300) -> dict[str, Any]:
    """INV-06: Global Zero-Conflict Invariant across random apply/steal/protected/unequip/rollback sequences."""
    t0 = time.perf_counter()
    ce = None
    checked = 0
    catalog = GameCatalog(REPO_ROOT / "data")

    with tempfile.TemporaryDirectory() as tmpdir:
        heroes, items = _make_backend_fixture(rng, num_heroes=5, extra_per_slot=3, partial_equip=True)
        backend = InMemoryFribbelsBackend(heroes, items)
        cfg = RuntimeConfig.from_env(saves_dir=Path(tmpdir))
        svc = FribbelsService(cfg, catalog=catalog, backend=backend)

        hero_ids = [h["id"] for h in heroes]
        items_by_slot: dict[str, list[str]] = {s: [] for s in GEAR_SLOTS}
        for it in items:
            items_by_slot[it["gear"]].append(it["id"])

        op_trace: list[dict[str, Any]] = []

        def _assert_zero_conflicts(step_idx: int, op: dict[str, Any]) -> dict[str, Any] | None:
            cur_h = backend.get_all_heroes()
            cur_i = backend.get_all_items()
            chk = verify_global_zero_conflicts(cur_h, cur_i)
            # Independent double check: item ID uniqueness across all hero equipment maps
            seen: dict[str, str] = {}
            ind_dup = None
            for h in cur_h:
                for sl, eq_it in (h.get("equipment") or {}).items():
                    if isinstance(eq_it, dict) and eq_it.get("id"):
                        iid = str(eq_it["id"])
                        if iid in seen:
                            ind_dup = {"item_id": iid, "heroes": [seen[iid], str(h["id"])], "slot": sl}
                            break
                        seen[iid] = str(h["id"])
                if ind_dup:
                    break
            if not chk["ok"] or ind_dup is not None:
                return {"step": step_idx, "op": op, "conflict_check": chk, "independent_dup": ind_dup, "trace_tail": op_trace[-6:]}
            return None

        for step in range(steps):
            action_kind = rng.choices(
                ("apply_clean", "apply_steal", "apply_steal_denied", "apply_protected", "apply_bad_slot", "unequip", "rollback"),
                weights=(25, 25, 10, 10, 5, 10, 15),
                k=1,
            )[0]
            target_hid = rng.choice(hero_ids)
            op_rec: dict[str, Any] = {"step": step, "kind": action_kind, "hero": target_hid}
            if action_kind in ("apply_clean", "apply_steal", "apply_steal_denied", "apply_protected"):
                cur_items = {it["id"]: it for it in backend.get_all_items()}
                k_slots = rng.randint(1, 6)
                chosen_slots = rng.sample(list(GEAR_SLOTS), k_slots)
                chosen_ids: list[str] = []
                for sl in chosen_slots:
                    pool = items_by_slot[sl]
                    if action_kind == "apply_clean":
                        clean_pool = [iid for iid in pool if not cur_items[iid].get("equippedById") or cur_items[iid]["equippedById"] == target_hid]
                        if clean_pool:
                            chosen_ids.append(rng.choice(clean_pool))
                    else:
                        chosen_ids.append(rng.choice(pool))
                if not chosen_ids:
                    continue
                op_rec["item_ids"] = chosen_ids
                allow_steal = action_kind in ("apply_steal", "apply_protected")
                protected = [rng.choice([h for h in hero_ids if h != target_hid])] if action_kind == "apply_protected" else None
                try:
                    svc.apply_build(
                        action="apply",
                        hero=target_hid,
                        item_ids=chosen_ids,
                        allow_steal=allow_steal,
                        protected_heroes=protected,
                    )
                    op_rec["outcome"] = "ok"
                except ValueError as exc:
                    op_rec["outcome"] = f"rejected:{str(exc)[:60]}"
            elif action_kind == "apply_bad_slot":
                dup_ids = items_by_slot["Weapon"][:2]
                op_rec["item_ids"] = dup_ids
                try:
                    svc.apply_build(action="apply", hero=target_hid, item_ids=dup_ids, allow_steal=True)
                    ce = {"step": step, "reason": "duplicate_slot_not_rejected", "op": op_rec}
                    break
                except ValueError:
                    op_rec["outcome"] = "rejected:dup_slot"
            elif action_kind == "unequip":
                backend.unequip_hero_by_id(target_hid)
                op_rec["outcome"] = "ok"
            elif action_kind == "rollback":
                if not svc._rollback_history:
                    continue
                rb_snap = rng.choice(svc._rollback_history[-5:])
                op_rec["rollback_id"] = rb_snap["rollback_id"]
                svc.apply_build(action="rollback", rollback_id=rb_snap["rollback_id"])
                op_rec["outcome"] = "ok"

            op_trace.append(op_rec)
            checked += 1
            ce = _assert_zero_conflicts(step, op_rec)
            if ce:
                break

        # Also verify detector sensitivity (negative sanity check: injected conflict MUST be detected)
        if ce is None:
            bad_h = backend.get_all_heroes()
            bad_i = backend.get_all_items()
            if len(bad_h) >= 2 and bad_i:
                bad_h[0].setdefault("equipment", {})["Weapon"] = copy.deepcopy(bad_i[0])
                bad_h[1].setdefault("equipment", {})["Weapon"] = copy.deepcopy(bad_i[0])
                det = verify_global_zero_conflicts(bad_h, bad_i)
                checked += 1
                if det["ok"] or det["duplicate_count"] < 1:
                    ce = {"reason": "detector_failed_to_catch_duplicate", "result": det}

    return {
        "id": "INV-06",
        "name": "全局零装备冲突不变量 (Global Zero-Conflict)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": f"随机状态机操作序列({steps}步: apply/steal/protected/rejected/unequip/rollback) + 独立冲突双检与注入检测验证",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "每步操作后 verify_global_zero_conflicts 恒为 ok=True（duplicate_count=0, mismatch_count=0），绝无同件装备跨英雄共穿。",
        "counterexample": ce,
    }


def verify_inv07(rng: random.Random, trials: int = 150) -> dict[str, Any]:
    """INV-07: Apply -> Immediate Rollback Exact Reversibility."""
    t0 = time.perf_counter()
    ce = None
    checked = 0
    catalog = GameCatalog(REPO_ROOT / "data")

    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = RuntimeConfig.from_env(saves_dir=Path(tmpdir))
        for t in range(trials):
            heroes, items = _make_backend_fixture(
                rng,
                num_heroes=rng.randint(3, 5),
                extra_per_slot=2,
                partial_equip=(t % 2 == 1),
            )
            backend = InMemoryFribbelsBackend(heroes, items)
            svc = FribbelsService(cfg, catalog=catalog, backend=backend)

            before_eq, before_owner = _snapshot_equipment_state(backend)
            target_hid = rng.choice([h["id"] for h in heroes])
            by_slot: dict[str, list[str]] = {s: [] for s in GEAR_SLOTS}
            for it in items:
                by_slot[it["gear"]].append(it["id"])
            chosen_slots = rng.sample(list(GEAR_SLOTS), rng.randint(1, 6))
            chosen_ids = [rng.choice(by_slot[sl]) for sl in chosen_slots]

            res = svc.apply_build(
                action="apply",
                hero=target_hid,
                item_ids=chosen_ids,
                allow_steal=True,
                save_previous_build=(t % 3 != 0),
            )
            rb = svc.apply_build(action="rollback", rollback_id=res["rollback_id"])
            after_eq, after_owner = _snapshot_equipment_state(backend)
            chk = verify_global_zero_conflicts(backend.get_all_heroes(), backend.get_all_items())
            checked += 1

            if after_eq != before_eq or after_owner != before_owner or not chk["ok"] or not rb["ok"]:
                ce = {
                    "trial": t,
                    "target_hero": target_hid,
                    "applied_item_ids": chosen_ids,
                    "eq_diff": {
                        hid: {"before": before_eq.get(hid), "after": after_eq.get(hid)}
                        for hid in set(before_eq) | set(after_eq)
                        if before_eq.get(hid) != after_eq.get(hid)
                    },
                    "owner_diff": {
                        iid: {"before": before_owner.get(iid), "after": after_owner.get(iid)}
                        for iid in set(before_owner) | set(after_owner)
                        if before_owner.get(iid) != after_owner.get(iid)
                    },
                    "conflict_check": chk,
                }
                break

    return {
        "id": "INV-07",
        "name": "换装回滚严格可逆性 (Apply -> Rollback Exact Reversibility)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": f"{trials}组随机多英雄初始态（含满穿/半穿/跨英雄多件抢装）apply 后立即 rollback 逐字段全量比对",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "每次 apply(allow_steal=True) 后立即 rollback 均严格还原所有英雄 equipment 映射与所有装备 equippedById/equippedByName。",
        "counterexample": ce,
    }


def verify_inv08() -> dict[str, Any]:
    """INV-08: Backup SHA-256 Immutability & Non-Overwrite Under Rapid Calls."""
    t0 = time.perf_counter()
    ce = None
    checked = 0
    catalog = GameCatalog(REPO_ROOT / "data")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        cfg = RuntimeConfig.from_env(saves_dir=tmp)
        backend = InMemoryFribbelsBackend([], [])
        svc = FribbelsService(cfg, catalog=catalog, backend=backend)

        payloads = [
            '{"heroes":[],"items":[]}',
            json.dumps({"heroes": [{"id": "h1", "name": "新月露娜"}], "items": [{"id": f"i{i}", "v": i} for i in range(200)]}, ensure_ascii=False),
        ]
        for p_idx, content in enumerate(payloads):
            src = tmp / f"save_{p_idx}.json"
            src.write_text(content, encoding="utf-8")
            orig_bytes = src.read_bytes()
            orig_sha = _sha256_file(src)

            seen_paths: set[Path] = set()
            for call_idx in range(10):
                lbl = "rapid" if call_idx < 7 else ""
                info = svc.backup_save(save_path=str(src), label=lbl)
                bk_path = Path(info["backup_path"]).resolve()
                checked += 1
                if not bk_path.is_file():
                    ce = {"reason": "backup_file_missing", "backup_path": str(bk_path)}
                    break
                if bk_path in seen_paths:
                    ce = {"reason": "backup_path_overwritten", "backup_path": str(bk_path), "call_idx": call_idx}
                    break
                seen_paths.add(bk_path)
                disk_sha = _sha256_file(bk_path)
                if disk_sha != orig_sha or info["sha256"] != orig_sha:
                    ce = {"reason": "sha256_mismatch", "orig": orig_sha, "disk": disk_sha, "reported": info["sha256"]}
                    break
                if src.read_bytes() != orig_bytes or _sha256_file(src) != orig_sha:
                    ce = {"reason": "source_mutated", "source": str(src)}
                    break
            if ce:
                break

    return {
        "id": "INV-08",
        "name": "备份 SHA-256 不可变性与防覆盖 (Backup SHA-256 Immutability)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": "多载荷临时文件同秒高频连续 10 次 backup_save（含同名标签与无标签）实盘 SHA-256 与唯一路径核验",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "每次备份均生成唯一文件路径不覆盖旧备份，备份文件落盘 SHA-256 与源文件严格一致且源文件零字节改动。",
        "counterexample": ce,
    }


def verify_inv09(rng: random.Random) -> dict[str, Any]:
    """INV-09: autosave.json Write Guard across all export/write paths."""
    t0 = time.perf_counter()
    ce = None
    checked = 0
    catalog = GameCatalog(REPO_ROOT / "data")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        autosave = tmp / "autosave.json"
        sentinel = '{"heroes":[],"items":[],"sentinel":"PROTECTED_AUTOSAVE_V1"}'
        autosave.write_text(sentinel, encoding="utf-8")
        orig_sha = _sha256_file(autosave)

        heroes, items = _make_backend_fixture(rng, num_heroes=2, extra_per_slot=1, partial_equip=False)
        input_save = tmp / "input_save.json"
        input_save.write_text(json.dumps({"heroes": heroes, "items": items}), encoding="utf-8")

        backend = InMemoryFribbelsBackend(heroes, items)
        cfg = RuntimeConfig.from_env(saves_dir=tmp)
        svc = FribbelsService(cfg, catalog=catalog, backend=backend)

        sub_dir = tmp / "nested"
        sub_dir.mkdir(parents=True, exist_ok=True)
        path_variants = [
            ("direct", str(autosave)),
            ("uppercase", str(tmp / "AUTOSAVE.JSON")),
            ("dotdot", str(sub_dir / ".." / "autosave.json")),
        ]

        # 1. load_and_merge(output_path=autosave, allow_overwrite_autosave=False)
        for tag, target_p in path_variants:
            checked += 1
            try:
                svc.load_and_merge(save_path=str(input_save), output_path=target_p, allow_overwrite_autosave=False)
                ce = {"path": "load_and_merge", "variant": tag, "reason": "did_not_refuse_autosave_overwrite"}
                break
            except ValueError:
                if _sha256_file(autosave) != orig_sha:
                    ce = {"path": "load_and_merge", "variant": tag, "reason": "autosave_sha_changed_after_refusal"}
                    break

        # 2. apply_build(action="export")
        if ce is None:
            for tag, target_p in path_variants:
                checked += 1
                try:
                    svc.apply_build(action="export", output_path=target_p, allow_overwrite_autosave=False)
                    ce = {"path": "apply_build:export", "variant": tag, "reason": "did_not_refuse_autosave_overwrite"}
                    break
                except ValueError:
                    if _sha256_file(autosave) != orig_sha:
                        ce = {"path": "apply_build:export", "variant": tag, "reason": "autosave_sha_changed_after_refusal"}
                        break

        # 3. apply_build(action="apply", output_path=autosave)
        if ce is None:
            checked += 1
            spare_ids = [f"spare-0-{sl}" for sl in GEAR_SLOTS]
            try:
                svc.apply_build(action="apply", hero="hero-0", item_ids=spare_ids, output_path=str(autosave), allow_overwrite_autosave=False)
                ce = {"path": "apply_build:apply", "reason": "did_not_refuse_autosave_overwrite"}
            except ValueError:
                if _sha256_file(autosave) != orig_sha:
                    ce = {"path": "apply_build:apply", "reason": "autosave_sha_changed_after_refusal"}

        # 4. apply_build(action="rollback", output_path=autosave)
        if ce is None and svc._rollback_history:
            checked += 1
            try:
                svc.apply_build(action="rollback", output_path=str(autosave), allow_overwrite_autosave=False)
                ce = {"path": "apply_build:rollback", "reason": "did_not_refuse_autosave_overwrite"}
            except ValueError:
                if _sha256_file(autosave) != orig_sha:
                    ce = {"path": "apply_build:rollback", "reason": "autosave_sha_changed_after_refusal"}

        # 5. Positive control: explicit allow_overwrite_autosave=True succeeds AND backs up original SHA-256
        if ce is None:
            checked += 1
            exp_res = svc.apply_build(action="export", output_path=str(autosave), allow_overwrite_autosave=True)
            bk_info = (exp_res.get("export") or {}).get("backup_before_write")
            if not bk_info or bk_info.get("sha256") != orig_sha:
                ce = {"path": "positive_control", "reason": "missing_or_wrong_pre_write_backup", "export": exp_res.get("export")}

    return {
        "id": "INV-09",
        "name": "autosave.json 写保护不变量 (Autosave Guard)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": "覆盖全部写盘路径(load_and_merge / export / apply / rollback) × 大小写与相对路径规避 + 显式放行前置备份正控",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": "未传 allow_overwrite_autosave=True 时所有写盘路径均抛出 ValueError 且 autosave.json SHA-256 零变动；显式放行时先生成原始 SHA-256 备份。",
        "counterexample": ce,
    }


def verify_inv10(rng: random.Random, known_sets: tuple[str, ...], rand_n: int) -> dict[str, Any]:
    """INV-10: augment_item Idempotency & Lock Field (`l` / `locked`) Equivalence."""
    t0 = time.perf_counter()
    ce = None
    checked = 0

    idemp_keys = (
        "wss",
        "reforgedWss",
        "dpsWss",
        "supportWss",
        "combatWss",
        "locked",
        "storage",
        "main",
        "substats",
        "allowedMods",
        "reforgeable",
        "upgradeable",
        "augmentedStats",
        "reforgedStats",
    )

    # Part A: Idempotency augment_item(augment_item(x)) == augment_item(x)
    for i in range(rand_n):
        it = gen_valid_item(rng, known_sets=known_sets, item_id=f"idemp-{i}")
        if rng.random() < 0.25:
            it["substats"][0]["value"] = float(it["substats"][0]["value"]) + 0.5
        if rng.random() < 0.3:
            it["l"] = rng.choice((True, False, 1, 0, "true", "false"))
        if rng.random() < 0.3:
            it["locked"] = rng.choice((True, False, 1, 0, "true", "false"))
        if rng.random() < 0.3:
            it["storage"] = rng.choice((True, False, "true", "false"))
        if rng.random() < 0.2:
            it["s"] = "0xdeadbeef"
        if rng.random() < 0.15:
            it["name"] = rng.choice(("Gaveleet's Edge", "Corinoa", "Normal Sword"))
        a1 = aug.augment_item(copy.deepcopy(it))
        a2 = aug.augment_item(copy.deepcopy(a1))
        checked += 1
        diffs = {k: [a1.get(k), a2.get(k)] for k in idemp_keys if a1.get(k) != a2.get(k)}
        if diffs:
            ce = {"scope": "idempotency", "item": it, "diffs": diffs}
            break

    # Part B: Exhaustive lock field equivalence (`l` vs `locked`, single-field & dual-field)
    base_item = {
        "id": "lock-probe",
        "gear": "Weapon",
        "set": "SpeedSet",
        "rank": "Epic",
        "level": 85,
        "enhance": 15,
        "main": {"type": "Attack", "value": 500},
        "substats": [{"type": "Speed", "value": 10, "rolls": 3}],
    }
    if ce is None:
        # B1: Single-field equivalence across all boolean encodings
        for val in (True, False, 1, 0, "true", "false", "1", "0", "yes", "no"):
            it_locked = dict(base_item, locked=val)
            it_l = dict(base_item, l=val)
            a_locked = aug.augment_item(copy.deepcopy(it_locked))
            a_l = aug.augment_item(copy.deepcopy(it_l))
            checked += 1
            if not (
                a_locked["locked"] == a_l["locked"] == ev.is_locked(it_locked) == ev.is_locked(it_l)
            ):
                ce = {
                    "scope": "single_field_lock_equivalence",
                    "value": val,
                    "augment_locked": a_locked["locked"],
                    "augment_l": a_l["locked"],
                    "is_locked_locked": ev.is_locked(it_locked),
                    "is_locked_l": ev.is_locked(it_l),
                }
                break

    if ce is None:
        # B2: Dual-field consistency: after augment_item(x), a["locked"] MUST agree with is_locked(x) and is_locked(a)
        for locked_v in (None, False, True):
            for l_v in (None, False, True):
                cand = copy.deepcopy(base_item)
                if locked_v is not None:
                    cand["locked"] = locked_v
                if l_v is not None:
                    cand["l"] = l_v
                a = aug.augment_item(copy.deepcopy(cand))
                checked += 1
                raw_is_locked = ev.is_locked(cand)
                post_is_locked = ev.is_locked(a)
                if not (a["locked"] == raw_is_locked == post_is_locked):
                    ce = {
                        "scope": "dual_field_lock_equivalence",
                        "item": cand,
                        "augment_item_locked": a["locked"],
                        "evaluator_is_locked_before": raw_is_locked,
                        "evaluator_is_locked_after": post_is_locked,
                        "root_cause": (
                            "local_mcp/augmenter.py:365 uses `locked if locked is not None else l` "
                            "whereas local_mcp/evaluator.py:491 uses `_as_bool(locked) or _as_bool(l)`; "
                            "when `locked=False` and `l=True` coexist, augment_item sets `locked=False` "
                            "while keeping `l=True`, causing `a['locked'] != is_locked(a)`."
                        ),
                    }
                    break
            if ce:
                break

    return {
        "id": "INV-10",
        "name": "增强幂等性与锁字段等价 (Augment Idempotency & Lock Equivalence)",
        "status": "PROVED" if ce is None else "COUNTEREXAMPLE",
        "method": f"随机幂等测试({rand_n}件) + 单字段10种布尔编码穷举 + 双字段(locked, l) 3×3 全组合穷举",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": (
            "augment_item 幂等性与单字段 locked/l 等价均通过，但在双字段组合 (locked=False, l=True) 下 "
            "augment_item['locked'] 与 evaluator.is_locked 语义分叉。"
            if ce
            else "augment_item 严格幂等且单/双字段 locked 与 l 在 augmenter 与 evaluator 间完全等价。"
        ),
        "counterexample": ce,
    }


def verify_inv11(
    rng: random.Random,
    rules_local: dict[str, Any],
    known_sets: tuple[str, ...],
    rand_n: int,
    live_items: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """INV-11: Cross-Engine Zero Drift vs sibling `weicoz-epic-seven/scripts/gear_eval.py`."""
    t0 = time.perf_counter()
    ge_path = discover_skill_gear_eval()
    if ge_path is None:
        return {
            "id": "INV-11",
            "name": "跨引擎零漂移 (Cross-Engine Zero Drift)",
            "status": "SKIPPED",
            "method": "未检测到同级 weicoz-skills/skills/weicoz-epic-seven/scripts/gear_eval.py，按规程记 SKIPPED 不伪造通过",
            "domain_size": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "details": "可通过环境变量 E7_GEAR_EVAL_PATH 指定对照引擎路径。",
            "counterexample": None,
        }

    # Load sibling gear_eval dynamically without polluting global state
    spec = importlib.util.spec_from_file_location("_weicoz_skill_gear_eval", str(ge_path))
    if spec is None or spec.loader is None:
        return {
            "id": "INV-11",
            "name": "跨引擎零漂移 (Cross-Engine Zero Drift)",
            "status": "SKIPPED",
            "method": f"无法加载模块规范: {ge_path}",
            "domain_size": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "details": "动态加载失败。",
            "counterexample": None,
        }
    ge = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ge
    spec.loader.exec_module(ge)  # type: ignore[union-attr]

    rules_skill = ge.load_gear_rules()
    rules_local_w = {"_compiled_bundle": ev._get_rules_bundle(rules_local)}
    rules_skill_w = {"_compiled_bundle": ge._get_rules_bundle(rules_skill)} if hasattr(ge, "_get_rules_bundle") else rules_skill
    profs_local = {st: ev.build_account_profile([], stage_override=st, rules=rules_local_w) for st in STAGES}
    profs_skill = {st: ge.AccountProfile.for_stage(st, rules=rules_skill_w) for st in STAGES}

    compare_top_keys = ("verdict", "es", "gs", "spd", "effective_level", "reforged_gs", "reforged_es", "reforged_spd", "scarcity", "locked")
    compare_mod_keys = ("recommended", "high_mod_potential", "source_stat", "target_stat", "effective_gs_gain", "net_total_gs_delta", "post_mod_reforged_es")

    def _diff_pair(rl: dict[str, Any], rs: dict[str, Any]) -> dict[str, Any]:
        diffs: dict[str, Any] = {}
        for k in compare_top_keys:
            if rl.get(k) != rs.get(k):
                diffs[k] = {"local_mcp": rl.get(k), "skill_gear_eval": rs.get(k)}
        ml, ms = rl.get("mod_potential") or {}, rs.get("mod_potential") or {}
        for k in compare_mod_keys:
            if ml.get(k) != ms.get(k):
                diffs[f"mod.{k}"] = {"local_mcp": ml.get(k), "skill_gear_eval": ms.get(k)}
        return diffs

    checked = 0
    golden_diffs: list[dict[str, Any]] = []
    random_drifts_by_kind: dict[str, dict[str, Any]] = {}
    live_diffs: list[dict[str, Any]] = []

    # 1. Golden cases (47 cases)
    golden_path = REPO_ROOT / "tests_mcp" / "golden_cases.json"
    golden_cases = json.loads(golden_path.read_text(encoding="utf-8"))["cases"]
    for c in golden_cases:
        st = c.get("stage", "mid_late")
        rl = ev.evaluate_piece(
            c["item"],
            set_counts=c.get("set_counts"),
            slot_set_counts=c.get("slot_set_counts"),
            profile=profs_local[st],
            rules=rules_local_w,
        )
        rs = ge.evaluate_piece(
            c["item"],
            set_counts=c.get("set_counts"),
            slot_set_counts=c.get("slot_set_counts"),
            profile=profs_skill[st],
            rules=rules_skill_w,
        )
        checked += 1
        d = _diff_pair(rl, rs)
        if d:
            golden_diffs.append({"case_id": c["id"], "diffs": d})

    # 2. Random samples (>= 300; include targeted scarce +0 uncohesive & mod-gem ties)
    total_rand = max(400, rand_n)
    for idx in range(total_rand):
        st = rng.choice(STAGES)
        if idx < 40:
            # Ensure scarce +0 0-flat low-ES samples are explored deterministically
            it = gen_valid_item(
                rng,
                known_sets=("RageSet", "ProtectionSet", "ImmunitySet", "InjurySet"),
                level=85,
                rank="Epic",
                enhance=0,
                allow_modified=False,
            )
        else:
            it = gen_valid_item(rng, known_sets=known_sets)
        rl = ev.evaluate_piece(it, profile=profs_local[st], rules=rules_local_w)
        rs = ge.evaluate_piece(it, profile=profs_skill[st], rules=rules_skill_w)
        checked += 1
        d = _diff_pair(rl, rs)
        if d:
            kind_key = ",".join(sorted(d.keys()))
            if kind_key not in random_drifts_by_kind:
                def _same_drift(cand: dict[str, Any]) -> bool:
                    c_l = ev.evaluate_piece(cand, profile=profs_local[st], rules=rules_local_w)
                    c_s = ge.evaluate_piece(cand, profile=profs_skill[st], rules=rules_skill_w)
                    cd = _diff_pair(c_l, c_s)
                    return any(k in cd for k in d)

                shrunk = shrink_item(it, _same_drift)
                sl = ev.evaluate_piece(shrunk, profile=profs_local[st], rules=rules_local_w)
                ss = ge.evaluate_piece(shrunk, profile=profs_skill[st], rules=rules_skill_w)
                random_drifts_by_kind[kind_key] = {
                    "stage": st,
                    "drift_fields": sorted(d.keys()),
                    "item": shrunk,
                    "diffs": _diff_pair(sl, ss),
                }

    # 3. Live inventory (1,897 items if discovered)
    live_count = 0
    if live_items:
        live_count = len(live_items)
        p_live_l = ev.build_account_profile(live_items, rules=rules_local_w)
        p_live_s = ge.AccountProfile.from_items(live_items, rules=rules_skill_w)
        rl_batch = ev.evaluate_batch(live_items, profile=p_live_l, rules=rules_local_w, include_mod_potential=True)
        rs_batch = ge.evaluate_batch(live_items, profile=p_live_s, rules=rules_skill_w, include_mod_potential=True) if hasattr(ge, "evaluate_batch") else [ge.evaluate_piece(it, profile=p_live_s, rules=rules_skill_w) for it in live_items]
        for it, rl, rs in zip(live_items, rl_batch, rs_batch):
            checked += 1
            d = _diff_pair(rl, rs)
            if d:
                live_diffs.append({"id": it.get("id"), "diffs": d})

    # 4. Also check gear_rules.json raw key parity (informational)
    rules_diff_keys: list[str] = []
    if rules_local != rules_skill:
        def _collect_diff(x: Any, y: Any, prefix: str = "") -> None:
            if type(x) is not type(y):
                rules_diff_keys.append(prefix or "<root>")
                return
            if isinstance(x, dict):
                for k in sorted(set(x) | set(y)):
                    p = f"{prefix}.{k}" if prefix else str(k)
                    if k not in x or k not in y:
                        rules_diff_keys.append(p)
                    else:
                        _collect_diff(x[k], y[k], p)
            elif x != y:
                rules_diff_keys.append(prefix)
        _collect_diff(rules_local, rules_skill)

    has_ce = bool(golden_diffs or random_drifts_by_kind or live_diffs)
    ce_payload = (
        {
            "golden_diff_count": len(golden_diffs),
            "golden_diffs": golden_diffs[:5],
            "random_drift_classes": list(random_drifts_by_kind.values()),
            "live_diff_count": len(live_diffs),
            "live_diffs": live_diffs[:5],
            "gear_rules_json_diffs": rules_diff_keys,
        }
        if has_ce
        else None
    )

    return {
        "id": "INV-11",
        "name": "跨引擎零漂移 (Cross-Engine Zero Drift)",
        "status": "PROVED" if not has_ce else "COUNTEREXAMPLE",
        "method": f"golden_cases({len(golden_cases)}条) + 随机样本({total_rand}件) + 实盘全量({live_count}件) 与 sibling gear_eval.py 逐字段对比",
        "domain_size": checked,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "details": (
            f"golden 0 差异、实盘 {live_count} 件 {len(live_diffs)} 差异，但在随机样本中发现 {len(random_drifts_by_kind)} 类真实跨引擎漂移"
            + (f"（另 gear_rules.json 字段差异: {rules_diff_keys}）。" if rules_diff_keys else "。")
            if has_ce
            else f"golden({len(golden_cases)}) + 随机({total_rand}) + 实盘({live_count}) 全量 0 漂移。"
        ),
        "counterexample": ce_payload,
    }


def run_all(seed: int = 20261208, trials: int = 2000, live_json: str = "") -> dict[str, Any]:
    t0 = time.perf_counter()
    rng = random.Random(seed)
    rules = ev.load_gear_rules()
    rules_w = {**rules, "_compiled_bundle": ev._get_rules_bundle(rules)}
    known_sets = tuple(sorted(ev.KNOWN_SETS))
    profiles = {st: ev.build_account_profile([], stage_override=st, rules=rules_w) for st in STAGES}

    live_path = discover_live_export(live_json)
    live_items: list[dict[str, Any]] | None = None
    if live_path is not None:
        try:
            raw_live = json.loads(live_path.read_text(encoding="utf-8"))
            if isinstance(raw_live, dict) and isinstance(raw_live.get("items"), list):
                live_items = raw_live["items"]
        except Exception:
            live_items = None

    results: list[dict[str, Any]] = [
        verify_inv01(rng, rules_w, known_sets, rand_n=trials),
        verify_inv02(rng, rules_w, profiles, known_sets, rand_n=max(2000, trials)),
        verify_inv03(rng, rules_w, known_sets, rand_n=trials),
        verify_inv04(rng, rules_w, known_sets, rand_n=max(2000, trials)),
        verify_inv05(rng, rules_w, profiles, known_sets, rand_n=trials, live_items=live_items),
        verify_inv06(rng, steps=300),
        verify_inv07(rng, trials=150),
        verify_inv08(),
        verify_inv09(rng),
        verify_inv10(rng, known_sets, rand_n=trials),
        verify_inv11(rng, rules, known_sets, rand_n=max(400, trials // 4), live_items=live_items),
    ]

    proved = sum(1 for r in results if r["status"] == "PROVED")
    counterexamples = sum(1 for r in results if r["status"] == "COUNTEREXAMPLE")
    skipped = sum(1 for r in results if r["status"] == "SKIPPED")
    elapsed_s = round(time.perf_counter() - t0, 3)

    return {
        "passed": counterexamples == 0,
        "summary": {
            "total": len(results),
            "proved": proved,
            "counterexamples": counterexamples,
            "skipped": skipped,
        },
        "seed": seed,
        "trials_per_inv": trials,
        "live_items_loaded": len(live_items) if live_items is not None else 0,
        "elapsed_s": elapsed_s,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="Fribbels-Epic-7-Optimizer 形式化不变量验证与反例搜索器 (INV-01..INV-11)")
    ap.add_argument("--seed", type=int, default=20261208, help="确定性随机种子（默认 20261208）")
    ap.add_argument("--trials", type=int, default=2000, help="单项随机采样基数（默认 2000）")
    ap.add_argument("--live-json", default="", help="可选：实盘存档 JSON 路径（默认按配置自动探测）")
    ap.add_argument("--json", "--json-out", dest="json_out", action="store_true", help="输出结构化 JSON 报告")
    args = ap.parse_args(argv)

    report = run_all(seed=args.seed, trials=args.trials, live_json=args.live_json)
    if args.json_out:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        s = report["summary"]
        print(
            f"=== Fribbels-Epic-7-Optimizer 不变量形式化审计 "
            f"(PROVED={s['proved']}, COUNTEREXAMPLE={s['counterexamples']}, SKIPPED={s['skipped']}, "
            f"live_items={report['live_items_loaded']}, elapsed={report['elapsed_s']:.2f}s) ==="
        )
        for r in report["results"]:
            print(
                f"[{r['status']:14s}] {r['id']} {r['name']} "
                f"(domain={r['domain_size']}, {r['elapsed_ms']:.1f}ms)"
            )
            if r["counterexample"] is not None:
                ce_str = json.dumps(r["counterexample"], ensure_ascii=False)
                print(f"   COUNTEREXAMPLE: {ce_str[:600]}{'...' if len(ce_str) > 600 else ''}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
