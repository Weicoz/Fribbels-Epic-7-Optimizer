"""Pure-Python port of Fribbels ItemAugmenter, Reforge, WSS, PriorityFilter & ModificationFilter.

Ensures raw items (e.g. from live-export JSON) have identical fields to Electron JS
before sending them to `backend.jar` HTTP APIs.
"""

from __future__ import annotations

import copy
import math
import uuid
from difflib import SequenceMatcher
from typing import Any

from local_mcp.i18n import GameCatalog

STAT_TYPES: tuple[str, ...] = (
    "Attack",
    "AttackPercent",
    "Defense",
    "DefensePercent",
    "Health",
    "HealthPercent",
    "Speed",
    "CriticalHitChancePercent",
    "CriticalHitDamagePercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
)

PLAIN_STATS = {
    "AttackPercent",
    "DefensePercent",
    "HealthPercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
}

REFORGED_MAIN_VALUES: dict[str, int] = {
    "Attack": 525,
    "Health": 2835,
    "Defense": 310,
    "CriticalHitDamagePercent": 70,
    "CriticalHitChancePercent": 60,
    "HealthPercent": 65,
    "DefensePercent": 65,
    "AttackPercent": 65,
    "EffectivenessPercent": 65,
    "EffectResistancePercent": 65,
    "Speed": 45,
}

PLAIN_ROLLS_TO_REFORGE = {0: 0, 1: 1, 2: 3, 3: 4, 4: 5, 5: 7, 6: 8}
CD_ROLLS_TO_REFORGE = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 7}
SPD_ROLLS_TO_REFORGE = {0: 0, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 4}

MAX_ROLLS_15: dict[str, int] = {
    "Epic": 9,
    "Heroic": 8,
    "Rare": 7,
    "Good": 6,
    "Normal": 5,
}

CONVERSION_NAMES: dict[str, str] = {
    "Weapon": "Corinoa",
    "Helmet": "Elsquare",
    "Armor": "Corimescent",
    "Necklace": "Corselium",
    "Ring": "Seekers Ring",
    "Boots": "Practical Boots",
}

# Exact Fribbels modification gem ranges (matches app/js/lib/constants.js modValues)
MOD_VALUES: dict[str, dict[str, dict[str, list[tuple[int, int]]]]] = {
    "reforged": {
        "lesser": {
            "Speed": [(2, 3), (3, 5), (5, 7), (7, 9), (9, 11), (10, 12)],
            "Health": [(190, 228), (312, 397), (442, 527), (545, 616), (650, 771), (813, 896)],
            "Defense": [(33, 39), (45, 70), (70, 92), (87, 104), (107, 127), (134, 148)],
            "Attack": [(39, 51), (64, 87), (91, 119), (111, 137), (135, 165), (175, 194)],
            "CriticalHitChancePercent": [(3, 4), (4, 6), (6, 8), (8, 11), (11, 13), (13, 15)],
            "CriticalHitDamagePercent": [(4, 5), (6, 8), (9, 12), (13, 16), (17, 19), (19, 21)],
            "AttackPercent": [(4, 6), (8, 11), (12, 15), (16, 19), (20, 22), (22, 24)],
            "DefensePercent": [(4, 6), (8, 11), (12, 15), (16, 19), (20, 22), (22, 24)],
            "HealthPercent": [(4, 6), (8, 11), (12, 15), (16, 19), (20, 22), (22, 24)],
            "EffectivenessPercent": [(4, 6), (8, 11), (12, 15), (16, 19), (20, 22), (22, 24)],
            "EffectResistancePercent": [(4, 6), (8, 11), (12, 15), (16, 19), (20, 22), (22, 24)],
        },
        "greater": {
            "Speed": [(2, 4), (4, 6), (6, 8), (8, 11), (10, 13), (11, 14)],
            "Health": [(214, 259), (347, 448), (490, 590), (602, 685), (715, 858), (897, 995)],
            "Defense": [(37, 44), (50, 79), (78, 103), (96, 116), (118, 142), (148, 165)],
            "Attack": [(44, 58), (72, 99), (101, 134), (123, 153), (149, 184), (194, 217)],
            "CriticalHitChancePercent": [(3, 5), (5, 8), (8, 11), (11, 14), (14, 16), (16, 18)],
            "CriticalHitDamagePercent": [(5, 8), (8, 11), (11, 15), (15, 19), (19, 22), (21, 24)],
            "AttackPercent": [(5, 9), (10, 14), (14, 18), (18, 22), (22, 25), (24, 27)],
            "DefensePercent": [(5, 9), (10, 14), (14, 18), (18, 22), (22, 25), (24, 27)],
            "HealthPercent": [(5, 9), (10, 14), (14, 18), (18, 22), (22, 25), (24, 27)],
            "EffectivenessPercent": [(5, 9), (10, 14), (14, 18), (18, 22), (22, 25), (24, 27)],
            "EffectResistancePercent": [(5, 9), (10, 14), (14, 18), (18, 22), (22, 25), (24, 27)],
        },
    },
    "unreforged": {
        "lesser": {
            "Speed": [(2, 3), (2, 4), (3, 5), (4, 6), (5, 7), (6, 8)],
            "Health": [(134, 172), (200, 285), (274, 359), (321, 392), (370, 491), (477, 560)],
            "Defense": [(24, 30), (27, 52), (43, 65), (51, 68), (62, 82), (80, 94)],
            "Attack": [(28, 40), (42, 65), (58, 86), (67, 93), (80, 110), (109, 128)],
            "CriticalHitChancePercent": [(2, 3), (2, 4), (3, 5), (4, 7), (6, 8), (7, 9)],
            "CriticalHitDamagePercent": [(3, 4), (4, 6), (6, 9), (9, 12), (11, 13), (12, 14)],
            "AttackPercent": [(3, 5), (5, 8), (8, 11), (11, 14), (13, 15), (14, 16)],
            "DefensePercent": [(3, 5), (5, 8), (8, 11), (11, 14), (13, 15), (14, 16)],
            "HealthPercent": [(3, 5), (5, 8), (8, 11), (11, 14), (13, 15), (14, 16)],
            "EffectivenessPercent": [(3, 5), (5, 8), (8, 11), (11, 14), (13, 15), (14, 16)],
            "EffectResistancePercent": [(3, 5), (5, 8), (8, 11), (11, 14), (13, 15), (14, 16)],
        },
        "greater": {
            "Speed": [(2, 4), (3, 5), (4, 6), (5, 8), (6, 9), (7, 10)],
            "Health": [(158, 203), (235, 336), (322, 422), (378, 461), (435, 578), (561, 659)],
            "Defense": [(28, 35), (32, 61), (51, 76), (60, 80), (73, 97), (94, 111)],
            "Attack": [(33, 47), (50, 77), (68, 101), (79, 109), (94, 129), (128, 151)],
            "CriticalHitChancePercent": [(2, 4), (3, 6), (5, 8), (7, 10), (9, 11), (10, 12)],
            "CriticalHitDamagePercent": [(4, 7), (6, 9), (8, 12), (11, 15), (13, 16), (14, 17)],
            "AttackPercent": [(4, 8), (7, 11), (10, 14), (13, 17), (15, 18), (16, 19)],
            "DefensePercent": [(4, 8), (7, 11), (10, 14), (13, 17), (15, 18), (16, 19)],
            "HealthPercent": [(4, 8), (7, 11), (10, 14), (13, 17), (15, 18), (16, 19)],
            "EffectivenessPercent": [(4, 8), (7, 11), (10, 14), (13, 17), (15, 18), (16, 19)],
            "EffectResistancePercent": [(4, 8), (7, 11), (10, 14), (13, 17), (15, 18), (16, 19)],
        },
    },
}


# Origin Lv78 gift gear exported by live-scanner with raw level=56 and code='esh1_*'
ORIGIN_LV78_MAIN_SIGNATURES: dict[str, int] = {
    "Speed": 40,
    "AttackPercent": 60,
    "DefensePercent": 60,
    "HealthPercent": 60,
    "EffectivenessPercent": 60,
    "EffectResistancePercent": 60,
    "CriticalHitChancePercent": 55,
    "CriticalHitDamagePercent": 65,
    "Attack": 475,
    "Defense": 285,
    "Health": 2565,
}


def _parse_bool_flag(value: Any, default: bool = False) -> bool:
    """Safely parse boolean flags without misinterpreting string 'false' or raw hex field `s`."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes"):
            return True
        if norm in ("false", "0", "no", "", "none", "null"):
            return False
    return default


def resolve_effective_level(item: dict[str, Any]) -> tuple[int, bool]:
    """Return (effective_level, was_corrected).

    Fixes Origin gift Lv78 items (`code` starting with `esh1_` and raw `level == 56`
    with Lv78+15 main stat values: 40 spd / 60% main / 475 atk / 285 def / 2565 hp / 55% cr / 65% cd).
    """
    raw_level = int(item.get("level") or 0)
    code = str(item.get("code") or "")
    if code.startswith("esh1_") and raw_level == 56:
        main = item.get("main") or {}
        main_type = str(main.get("type") or "")
        main_val = int(round(float(main.get("value") or 0)))
        expected = ORIGIN_LV78_MAIN_SIGNATURES.get(main_type)
        if expected is not None and main_val == expected:
            return 78, True
    return raw_level, False


def is_gaveleets(item: dict[str, Any]) -> bool:
    name = str(item.get("name") or "")
    level = int(item.get("level") or 0)
    if not name or level != 85:
        return False
    return SequenceMatcher(None, "gaveleet's", name.lower()).ratio() > 0.45 or "gaveleet" in name.lower()


def is_reforgeable(item: dict[str, Any]) -> bool:
    return int(item.get("level") or 0) == 85 and not is_gaveleets(item)


def is_reforgeable_now(item: dict[str, Any]) -> bool:
    return int(item.get("level") or 0) == 85 and int(item.get("enhance") or 0) == 15 and not is_gaveleets(item)


def _get_max_rolls(rank: str, enhance: int) -> int:
    base = MAX_ROLLS_15.get(rank, 9)
    if enhance >= 15:
        return base
    if enhance >= 12:
        return base - 1
    if enhance >= 9:
        return base - 2
    if enhance >= 6:
        return base - 3
    if enhance >= 3:
        return base - 4
    return base - 5


def _reforge_delta(stat_type: str, rolls: int) -> int:
    r = max(1, min(int(rolls or 1), 6))
    if stat_type in PLAIN_STATS:
        return PLAIN_ROLLS_TO_REFORGE[r]
    if stat_type == "CriticalHitChancePercent":
        return r
    if stat_type == "CriticalHitDamagePercent":
        return CD_ROLLS_TO_REFORGE[r]
    if stat_type == "Attack":
        return 11 * r
    if stat_type == "Defense":
        return 9 * r
    if stat_type == "Health":
        return 56 * r
    if stat_type == "Speed":
        return SPD_ROLLS_TO_REFORGE[r]
    return 0


def _compute_reforge_substats(item: dict[str, Any]) -> None:
    main = item.get("main") or {}
    main_type = str(main.get("type") or "")
    main_val = int(round(float(main.get("value") or 0)))
    main["value"] = main_val
    reforgeable = is_reforgeable(item)
    main["reforgedValue"] = REFORGED_MAIN_VALUES.get(main_type, main_val) if reforgeable else main_val

    substats = item.get("substats") or []
    level = int(item.get("level") or 0)
    enhance = int(item.get("enhance") or 0)
    rank = str(item.get("rank") or "Epic")

    total_rolls = 0
    for sub in substats:
        st = str(sub.get("type") or "")
        val = int(round(float(sub.get("value") or 0)))
        sub["value"] = val

        if st in PLAIN_STATS:
            s_max = max(1, math.floor(val / (5 if level == 88 else 4)))
            s_min = max(1, math.ceil(val / (9 if level == 88 else 8)))
            multi = 7.0 if level == 88 else 6.0
        elif st == "CriticalHitChancePercent":
            s_max = max(1, math.floor(val / 3))
            s_min = max(1, math.ceil(val / (6 if level == 88 else 5)))
            multi = 4.5 if level == 88 else 4.0
        elif st == "CriticalHitDamagePercent":
            s_max = max(1, math.floor(val / 4))
            s_min = max(1, math.ceil(val / (8 if level == 88 else 7)))
            multi = 6.0 if level == 88 else 5.5
        elif st == "Attack":
            multi = 45.0 if level == 88 else 39.0
            s_max = s_min = max(1, int(round(val / multi)))
        elif st == "Defense":
            multi = 36.0 if level == 88 else 31.0
            s_max = s_min = max(1, int(round(val / multi)))
        elif st == "Health":
            multi = 203.0 if level == 88 else 174.0
            s_max = s_min = max(1, int(round(val / multi)))
        elif st == "Speed":
            s_max = max(1, int(round(val / 2.0)))
            s_min = max(1, math.ceil(val / (5 if level == 88 else 4)))
            multi = 3.5 if level == 88 else 3.0
        else:
            s_max = s_min = 1
            multi = 1.0

        sub["_min_r"] = s_min
        sub["_max_r"] = s_max
        sub["_multi"] = multi
        if sub.get("rolls") is None:
            sub["rolls"] = s_min
        else:
            sub["rolls"] = max(1, int(sub["rolls"]))
        total_rolls += int(sub["rolls"])

    max_rolls = _get_max_rolls(rank, enhance)
    if substats and total_rolls < max_rolls:
        for _ in range(max_rolls - total_rolls):
            best_sub = None
            best_diff = -1e9
            for sub in substats:
                if int(sub["rolls"]) + 1 > int(sub["_max_r"]):
                    continue
                diff = (sub["value"] - sub["rolls"] * sub["_multi"]) / max(sub["_multi"], 1e-6)
                if diff > best_diff:
                    best_diff = diff
                    best_sub = sub
            if best_sub is None:
                break
            best_sub["rolls"] = int(best_sub["rolls"]) + 1

    for sub in substats:
        st = str(sub.get("type") or "")
        val = int(sub["value"])
        if reforgeable:
            sub["reforgedValue"] = val + _reforge_delta(st, int(sub.get("rolls") or 1))
        else:
            sub["reforgedValue"] = val
        sub.pop("_min_r", None)
        sub.pop("_max_r", None)
        sub.pop("_multi", None)


def calculate_wss_values(stats: dict[str, Any]) -> tuple[int, int, int, int]:
    """Mirror `ItemDb.calculateWss` exact weights."""
    atk_p = float(stats.get("AttackPercent", 0) or 0)
    def_p = float(stats.get("DefensePercent", 0) or 0)
    hp_p = float(stats.get("HealthPercent", 0) or 0)
    res_p = float(stats.get("EffectResistancePercent", 0) or 0)
    eff_p = float(stats.get("EffectivenessPercent", 0) or 0)
    spd = float(stats.get("Speed", 0) or 0)
    cd = float(stats.get("CriticalHitDamagePercent", 0) or 0)
    cr = float(stats.get("CriticalHitChancePercent", 0) or 0)
    atk_f = float(stats.get("Attack", 0) or 0) * (3.46 / 39.0)
    def_f = float(stats.get("Defense", 0) or 0) * (4.99 / 31.0)
    hp_f = float(stats.get("Health", 0) or 0) * (3.09 / 174.0)

    wss = atk_p + def_p + hp_p + res_p + eff_p + spd * 2.0 + cd * (8.0 / 7.0) + cr * (8.0 / 5.0) + atk_f + def_f + hp_f
    dps = atk_p + spd * 2.0 + cd * (8.0 / 7.0) + cr * (8.0 / 5.0) + atk_f
    support = def_p + hp_p + res_p + spd * 2.0 + def_f + hp_f
    combat = atk_p + def_p + hp_p + spd * 2.0 + cd * (8.0 / 7.0) + cr * (8.0 / 5.0) + atk_f + def_f + hp_f
    return int(round(wss)), int(round(dps)), int(round(support)), int(round(combat))


def augment_item(raw_item: dict[str, Any]) -> dict[str, Any]:
    """Augment a single item in-place (returning it) to match Fribbels backend expectations."""
    item = raw_item
    if not item.get("id"):
        item["id"] = str(uuid.uuid4())
    else:
        item["id"] = str(item["id"])

    if item.get("ingameId") is not None:
        item["ingameId"] = str(item["ingameId"])
    else:
        item["ingameId"] = item["id"]

    # CRITICAL: Java ItemsRequestHandler.mergeHeroes uses Collectors.groupingBy(Item::getIngameEquippedId)
    # which throws NullPointerException if ingameEquippedId is null! Always keep non-null string.
    eq_id = item.get("ingameEquippedId")
    if eq_id is None or str(eq_id).strip() == "":
        item["ingameEquippedId"] = "undefined"
    else:
        item["ingameEquippedId"] = str(eq_id)

    item["enhance"] = int(item.get("enhance") or 0)
    item["level"] = int(item.get("level") or 0)
    raw_locked = item.get("locked") if item.get("locked") is not None else item.get("l")
    item["locked"] = _parse_bool_flag(raw_locked, False)
    # Storage is a boolean field in Fribbels saves; never derive it from raw live-export hex field `s`.
    item["storage"] = _parse_bool_flag(item.get("storage"), False)
    item["disableMods"] = _parse_bool_flag(item.get("disableMods"), False)
    item["substats"] = item.get("substats") or []
    item["main"] = item.get("main") or {"type": "Attack", "value": 0}

    _compute_reforge_substats(item)

    # Material detection (Conversion vs Hunt)
    gear = str(item.get("gear") or "")
    name = str(item.get("name") or "")
    conv_name = CONVERSION_NAMES.get(gear, "")
    if name and conv_name and SequenceMatcher(None, name.lower(), conv_name.lower()).ratio() > 0.85:
        item["material"] = "Conversion"
        item["convertable"] = 1
    elif is_reforgeable(item):
        item.setdefault("material", "Hunt")
        item["convertable"] = int(item.get("convertable") or 0)
    else:
        item.setdefault("material", "Unknown")
        item["convertable"] = 0

    # Augmented stats
    aug: dict[str, Any] = {st: 0 for st in STAT_TYPES}
    aug["mainType"] = item["main"]["type"]
    aug["mainValue"] = item["main"]["value"]
    allowed = list(STAT_TYPES)
    if item["main"]["type"] in allowed:
        allowed.remove(item["main"]["type"])
    for sub in item["substats"]:
        st = sub["type"]
        aug[st] = sub["value"]
        if not sub.get("modified") and st in allowed:
            allowed.remove(st)
    if gear == "Weapon":
        for bad in ("Defense", "DefensePercent"):
            if bad in allowed:
                allowed.remove(bad)
    elif gear == "Armor":
        for bad in ("Attack", "AttackPercent"):
            if bad in allowed:
                allowed.remove(bad)
    item["augmentedStats"] = aug
    item["allowedMods"] = "|" + "|".join(allowed) + "|"

    # Reforged stats
    ref: dict[str, Any] = {st: 0 for st in STAT_TYPES}
    if is_reforgeable(item):
        ref["mainType"] = item["main"]["type"]
        ref["mainValue"] = item["main"]["reforgedValue"]
        for sub in item["substats"]:
            ref[sub["type"]] = sub["reforgedValue"]
        item["reforgeable"] = 1
    else:
        ref["mainType"] = item["main"]["type"]
        ref["mainValue"] = item["main"]["value"]
        for sub in item["substats"]:
            ref[sub["type"]] = sub["value"]
        item["reforgeable"] = 0
    item["reforgedStats"] = ref
    item["upgradeable"] = 1 if (item["reforgeable"] or item["enhance"] < 15) else 0

    wss, _, _, _ = calculate_wss_values(aug)
    ref_wss, dps_wss, sup_wss, cmb_wss = calculate_wss_values(ref)
    item["wss"] = wss
    item["reforgedWss"] = ref_wss
    item["dpsWss"] = dps_wss
    item["supportWss"] = sup_wss
    item["combatWss"] = cmb_wss
    return item


def augment_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [augment_item(item) for item in items]


def is_live_export_payload(data: dict[str, Any]) -> bool:
    """Detect Fribbels live scanner export vs full Fribbels optimizer save."""
    if "inventory" in data:
        return True
    heroes = data.get("heroes") or []
    if heroes:
        h0 = heroes[0]
        if isinstance(h0.get("id"), int) or ("equipment" not in h0 and "awaken" in h0):
            return True
    items = data.get("items") or []
    if items and "augmentedStats" not in items[0]:
        return True
    return False


def build_merge_heroes(raw_heroes: list[dict[str, Any]], catalog: GameCatalog) -> list[dict[str, Any]]:
    """Build `MergeHero` list matching `app/js/lib/importer.js:387-409` for `/items/mergeHeroes`."""
    merged: list[dict[str, Any]] = []
    for raw in raw_heroes:
        name = str(raw.get("name") or "")
        stars = int(raw.get("stars") or 6)
        template = catalog.build_new_hero_template(name, hero_uuid=str(uuid.uuid4()), stars=stars)
        if template is None:
            continue
        merged.append(
            {
                "id": str(raw.get("id")),
                "name": name,
                "stars": stars,
                "data": template,
            }
        )
    return merged


def apply_substat_mods(
    items: list[dict[str, Any]],
    *,
    keep_stats: list[str],
    discard_stats: list[str],
    ignore_stats: list[str] | None = None,
    mod_grade: str = "greater",
    roll_quality: float = 50.0,
    limit_rolls: int = 1,
    keep_stat_options: str = "neverReplace",
) -> list[dict[str, Any]]:
    """Pure-Python port of `app/js/lib/modificationFilter.js:apply`."""
    ignore_set = set(ignore_stats or [])
    keep_set = set(keep_stats)
    discard_set = set(discard_stats)
    quality = max(0.0, min(float(roll_quality) / 100.0, 1.0))
    grade = "greater" if str(mod_grade).lower() != "lesser" else "lesser"

    output: list[dict[str, Any]] = []
    for item in items:
        item["modId"] = item["id"]
        item["upgradeable"] = 0
        output.append(item)

        if item.get("disableMods") or int(item.get("enhance") or 0) != 15:
            continue

        substats = item.get("substats") or []
        existing_types = {s["type"] for s in substats}
        modded_idx = next((i for i, s in enumerate(substats) if s.get("modified")), -1)
        main_type = item.get("main", {}).get("type", "")
        gear = item.get("gear", "")
        reforged_key = "reforged" if (is_reforgeable(item) or int(item.get("level") or 0) == 90) else "unreforged"

        for idx, sub in enumerate(substats):
            st = sub["type"]
            if st in ignore_set:
                continue
            if modded_idx > -1 and modded_idx != idx:
                continue
            if not sub.get("modified") and st not in discard_set and st not in keep_set:
                continue
            rolls = int(sub.get("rolls") or 1)
            if rolls > limit_rolls:
                continue

            for repl in keep_stats:
                if repl == main_type or repl in ignore_set:
                    continue
                if gear == "Weapon" and "Defense" in repl:
                    continue
                if gear == "Armor" and "Attack" in repl:
                    continue
                if repl in existing_types and st != repl:
                    continue
                if st in keep_set and keep_stat_options == "neverReplace" and not sub.get("modified"):
                    continue

                roll_idx = max(0, min(rolls - 1, 5))
                lo, hi = MOD_VALUES[reforged_key][grade][repl][roll_idx]
                val_q = int(round(lo + (hi - lo) * quality))
                if st == repl and int(sub.get("value") or 0) >= val_q:
                    continue

                item_copy = copy.deepcopy(item)
                sub_copy = item_copy["substats"][idx]
                orig_type = sub_copy["type"]
                orig_val = sub_copy["value"]
                sub_copy["originalType"] = orig_type
                sub_copy["originalValue"] = orig_val
                sub_copy["type"] = repl
                sub_copy["value"] = val_q
                sub_copy["reforgedValue"] = val_q
                sub_copy["modified"] = True

                item_copy["augmentedStats"][orig_type] = 0
                item_copy["augmentedStats"][repl] = val_q
                item_copy["reforgedStats"][orig_type] = 0
                item_copy["reforgedStats"][repl] = val_q
                item_copy["upgradeable"] = 1
                item_copy["modId"] = str(uuid.uuid4())
                item_copy["mod"] = {
                    "originalType": orig_type,
                    "originalValue": orig_val,
                    "type": repl,
                    "value": val_q,
                    "index": idx,
                }
                output.append(item_copy)
    return output


def apply_priority_filter(
    items: list[dict[str, Any]],
    all_items: list[dict[str, Any]],
    base_stats: dict[str, Any],
    *,
    priorities: dict[str, float],
    top_percent: float = 100.0,
    predict_reforges: bool = True,
) -> list[dict[str, Any]]:
    """Mirror `app/js/lib/priorityFilter.js`."""
    if top_percent >= 100 or not any(float(v) != 0 for v in priorities.values()):
        return items

    p_atk = float(priorities.get("atk", 0) or 0)
    p_hp = float(priorities.get("hp", 0) or 0)
    p_def = float(priorities.get("def", 0) or 0)
    p_spd = float(priorities.get("spd", 0) or 0)
    p_cr = float(priorities.get("cr", 0) or 0)
    p_cd = float(priorities.get("cd", 0) or 0)
    p_eff = float(priorities.get("eff", 0) or 0)
    p_res = float(priorities.get("res", 0) or 0)

    b_atk = max(float(base_stats.get("atk", 1000) or 1000), 1.0)
    b_hp = max(float(base_stats.get("hp", 5000) or 5000), 1.0)
    b_def = max(float(base_stats.get("def", 600) or 600), 1.0)

    def _main(stats: dict[str, Any], st: str) -> float:
        return float(stats.get("mainValue", 0) or 0) if stats.get("mainType") == st else 0.0

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        stats = item.get("reforgedStats") if predict_reforges else item.get("augmentedStats")
        stats = stats or item.get("augmentedStats") or {}
        atk_r = (float(stats.get("AttackPercent", 0)) + _main(stats, "AttackPercent") + (float(stats.get("Attack", 0)) + _main(stats, "Attack")) / b_atk * 100.0) / 8.0
        hp_r = (float(stats.get("HealthPercent", 0)) + _main(stats, "HealthPercent") + (float(stats.get("Health", 0)) + _main(stats, "Health")) / b_hp * 100.0) / 8.0
        def_r = (float(stats.get("DefensePercent", 0)) + _main(stats, "DefensePercent") + (float(stats.get("Defense", 0)) + _main(stats, "Defense")) / b_def * 100.0) / 8.0
        spd_r = (float(stats.get("Speed", 0)) + _main(stats, "Speed")) / 4.0
        cr_r = (float(stats.get("CriticalHitChancePercent", 0)) + _main(stats, "CriticalHitChancePercent")) / 5.0
        cd_r = (float(stats.get("CriticalHitDamagePercent", 0)) + _main(stats, "CriticalHitDamagePercent")) / 7.0
        eff_r = (float(stats.get("EffectivenessPercent", 0)) + _main(stats, "EffectivenessPercent")) / 8.0
        res_r = (float(stats.get("EffectResistancePercent", 0)) + _main(stats, "EffectResistancePercent")) / 8.0

        score = atk_r * p_atk + hp_r * p_hp + def_r * p_def + spd_r * p_spd + cr_r * p_cr + cd_r * p_cd + eff_r * p_eff + res_r * p_res
        item["score"] = score
        item["priority"] = int(round(score))
        groups.setdefault(str(item.get("gear") or ""), []).append(item)

    passed: list[dict[str, Any]] = []
    for gear, gear_list in groups.items():
        gear_list.sort(key=lambda x: float(x.get("score", 0)), reverse=True)
        keep_n = max(1, math.ceil((top_percent / 100.0) * len(gear_list)))
        passed.extend(gear_list[:keep_n])
    return passed
