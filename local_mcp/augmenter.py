"""Pure-Python port of Fribbels ItemAugmenter, Reforge, WSS, PriorityFilter & ModificationFilter."""

from __future__ import annotations

import math
import uuid
from collections import Counter
from difflib import SequenceMatcher
from functools import lru_cache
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
PLAIN_STATS = {"AttackPercent", "DefensePercent", "HealthPercent", "EffectivenessPercent", "EffectResistancePercent"}
_ZERO_STATS: dict[str, int] = {st: 0 for st in STAT_TYPES}
_STAT_BIT = {st: 1 << i for i, st in enumerate(STAT_TYPES)}
_GEAR_MASK = {
    "Weapon": _STAT_BIT["Defense"] | _STAT_BIT["DefensePercent"],
    "Armor": _STAT_BIT["Attack"] | _STAT_BIT["AttackPercent"],
}
_ALLOWED_BY_MASK = tuple(
    "|" + "|".join(st for i, st in enumerate(STAT_TYPES) if not (m & (1 << i))) + "|"
    for m in range(1 << len(STAT_TYPES))
)

REFORGED_MAIN_VALUES: dict[str, int] = {
    "Attack": 525,
    "Health": 2835,
    "Defense": 310,
    "Speed": 45,
    "CriticalHitDamagePercent": 70,
    "CriticalHitChancePercent": 60,
    **{s: 65 for s in PLAIN_STATS},
}
PLAIN_ROLLS_TO_REFORGE = {0: 0, 1: 1, 2: 3, 3: 4, 4: 5, 5: 7, 6: 8}
CD_ROLLS_TO_REFORGE = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 7}
SPD_ROLLS_TO_REFORGE = {0: 0, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 4}
_REFORGE_TABLE: dict[str, tuple[int, ...]] = {
    **{s: (0, 1, 3, 4, 5, 7, 8) for s in PLAIN_STATS},
    "Speed": (0, 0, 1, 2, 3, 4, 4),
    "CriticalHitDamagePercent": (0, 1, 2, 3, 4, 6, 7),
    "CriticalHitChancePercent": (0, 1, 2, 3, 4, 5, 6),
    "Attack": (0, 11, 22, 33, 44, 55, 66),
    "Defense": (0, 9, 18, 27, 36, 45, 54),
    "Health": (0, 56, 112, 168, 224, 280, 336),
}
MAX_ROLLS_15: dict[str, int] = {"Epic": 9, "Heroic": 8, "Rare": 7, "Good": 6, "Normal": 5}
CONVERSION_NAMES: dict[str, str] = {
    "Weapon": "Corinoa",
    "Helmet": "Elsquare",
    "Armor": "Corimescent",
    "Necklace": "Corselium",
    "Ring": "Seekers Ring",
    "Boots": "Practical Boots",
}
_GAVELEET_COUNTS = tuple(Counter("gaveleet's").items())
_CONV_META = {g: (v.lower(), len(v), tuple(Counter(v.lower()).items())) for g, v in CONVERSION_NAMES.items()}
_ATK_W, _DEF_W, _HP_W, _CD_W, _CR_W = 3.46 / 39.0, 4.99 / 31.0, 3.09 / 174.0, 8.0 / 7.0, 8.0 / 5.0
_STAT_INFO: dict[str, tuple[int, float, int, tuple[int, ...]]] = {
    st: (_STAT_BIT[st], w, bkt, _REFORGE_TABLE[st])
    for st, (w, bkt) in (
        ("AttackPercent", (1.0, 0)),
        ("Attack", (_ATK_W, 0)),
        ("CriticalHitDamagePercent", (_CD_W, 0)),
        ("CriticalHitChancePercent", (_CR_W, 0)),
        ("Speed", (2.0, 1)),
        ("DefensePercent", (1.0, 2)),
        ("HealthPercent", (1.0, 2)),
        ("Defense", (_DEF_W, 2)),
        ("Health", (_HP_W, 2)),
        ("EffectResistancePercent", (1.0, 3)),
        ("EffectivenessPercent", (1.0, 4)),
    )
}
_MOD_KEYS = ("Speed", "Health", "Defense", "Attack", "CriticalHitChancePercent", "CriticalHitDamagePercent")
_MOD_SPEC = {
    "reforged": {
        "lesser": (
            [(2, 3), (3, 5), (5, 7), (7, 9), (9, 11), (10, 12)],
            [(190, 228), (312, 397), (442, 527), (545, 616), (650, 771), (813, 896)],
            [(33, 39), (45, 70), (70, 92), (87, 104), (107, 127), (134, 148)],
            [(39, 51), (64, 87), (91, 119), (111, 137), (135, 165), (175, 194)],
            [(3, 4), (4, 6), (6, 8), (8, 11), (11, 13), (13, 15)],
            [(4, 5), (6, 8), (9, 12), (13, 16), (17, 19), (19, 21)],
            [(4, 6), (8, 11), (12, 15), (16, 19), (20, 22), (22, 24)],
        ),
        "greater": (
            [(2, 4), (4, 6), (6, 8), (8, 11), (10, 13), (11, 14)],
            [(214, 259), (347, 448), (490, 590), (602, 685), (715, 858), (897, 995)],
            [(37, 44), (50, 79), (78, 103), (96, 116), (118, 142), (148, 165)],
            [(44, 58), (72, 99), (101, 134), (123, 153), (149, 184), (194, 217)],
            [(3, 5), (5, 8), (8, 11), (11, 14), (14, 16), (16, 18)],
            [(5, 8), (8, 11), (11, 15), (15, 19), (19, 22), (21, 24)],
            [(5, 9), (10, 14), (14, 18), (18, 22), (22, 25), (24, 27)],
        ),
    },
    "unreforged": {
        "lesser": (
            [(2, 3), (2, 4), (3, 5), (4, 6), (5, 7), (6, 8)],
            [(134, 172), (200, 285), (274, 359), (321, 392), (370, 491), (477, 560)],
            [(24, 30), (27, 52), (43, 65), (51, 68), (62, 82), (80, 94)],
            [(28, 40), (42, 65), (58, 86), (67, 93), (80, 110), (109, 128)],
            [(2, 3), (2, 4), (3, 5), (4, 7), (6, 8), (7, 9)],
            [(3, 4), (4, 6), (6, 9), (9, 12), (11, 13), (12, 14)],
            [(3, 5), (5, 8), (8, 11), (11, 14), (13, 15), (14, 16)],
        ),
        "greater": (
            [(2, 4), (3, 5), (4, 6), (5, 8), (6, 9), (7, 10)],
            [(158, 203), (235, 336), (322, 422), (378, 461), (435, 578), (561, 659)],
            [(28, 35), (32, 61), (51, 76), (60, 80), (73, 97), (94, 111)],
            [(33, 47), (50, 77), (68, 101), (79, 109), (94, 129), (128, 151)],
            [(2, 4), (3, 6), (5, 8), (7, 10), (9, 11), (10, 12)],
            [(4, 7), (6, 9), (8, 12), (11, 15), (13, 16), (14, 17)],
            [(4, 8), (7, 11), (10, 14), (13, 17), (15, 18), (16, 19)],
        ),
    },
}
MOD_VALUES: dict[str, dict[str, dict[str, list[tuple[int, int]]]]] = {
    rk: {gk: {**dict(zip(_MOD_KEYS, rows[:6])), **{s: list(rows[6]) for s in PLAIN_STATS}} for gk, rows in gmap.items()}
    for rk, gmap in _MOD_SPEC.items()
}
ORIGIN_LV78_MAIN_SIGNATURES: dict[str, int] = {
    "Speed": 40,
    "CriticalHitChancePercent": 50,
    "CriticalHitDamagePercent": 60,
    "Attack": 475,
    "Defense": 285,
    "Health": 2450,
    **{s: 60 for s in PLAIN_STATS},
}


def _parse_bool_flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if type(value) is bool:
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        if (norm := value.strip().lower()) in ("true", "1", "yes"):
            return True
        if norm in ("false", "0", "no", "", "none", "null"):
            return False
    return default


def resolve_effective_level(item: dict[str, Any]) -> tuple[int, bool]:
    raw_level, code = int(item.get("level") or 0), item.get("code")
    if raw_level == 56 and isinstance(code, str) and code.startswith("esh1_"):
        main = item.get("main") or {}
        try:
            mv = float(main.get("value") or 0)
        except (TypeError, ValueError):
            mv = 0.0
        if (exp := ORIGIN_LV78_MAIN_SIGNATURES.get(str(main.get("type") or ""))) is not None and mv >= exp:
            return 78, True
    return raw_level, False


@lru_cache(maxsize=2048)
def _is_gaveleets_name(name: str) -> bool:
    low = name.lower()
    if "gaveleet" in low:
        return True
    n = len(low)
    return (
        3 <= n <= 34
        and 2 * sum(min(low.count(ch), cnt) for ch, cnt in _GAVELEET_COUNTS) > 0.45 * (10 + n)
        and SequenceMatcher(None, "gaveleet's", low).ratio() > 0.45
    )


@lru_cache(maxsize=2048)
def _is_conversion_name(gear: str, name: str) -> bool:
    meta = _CONV_META.get(gear)
    if meta is None:
        return False
    conv_low, clen, counts = meta
    low = name.lower()
    if low == conv_low:
        return True
    n, limit = len(low), 0.85 * (len(low) + clen)
    return (
        2 * (n if n < clen else clen) > limit
        and 2 * sum(min(low.count(ch), cnt) for ch, cnt in counts) > limit
        and SequenceMatcher(None, low, conv_low).ratio() > 0.85
    )


def _is_non_reforgeable_code(code: Any) -> bool:
    return bool(code) and str(code).strip().lower().startswith("eus")


def is_gaveleets(item: dict[str, Any]) -> bool:
    return bool(name := item.get("name")) and int(item.get("level") or 0) == 85 and _is_gaveleets_name(str(name))


def is_reforgeable(item: dict[str, Any]) -> bool:
    return (
        int(item.get("level") or 0) == 85
        and not _is_non_reforgeable_code(item.get("code"))
        and (not (name := item.get("name")) or not _is_gaveleets_name(str(name)))
    )


def is_reforgeable_now(item: dict[str, Any]) -> bool:
    return (
        int(item.get("level") or 0) == 85
        and int(item.get("enhance") or 0) == 15
        and not _is_non_reforgeable_code(item.get("code"))
        and (not (name := item.get("name")) or not _is_gaveleets_name(str(name)))
    )


def _get_max_rolls(rank: str, enhance: int) -> int:
    return MAX_ROLLS_15.get(rank, 9) - max(0, 5 - enhance // 3)


def _reforge_delta(stat_type: str, rolls: int) -> int:
    return tbl[1 if rolls < 1 else (6 if rolls > 6 else rolls)] if (tbl := _REFORGE_TABLE.get(stat_type)) else 0


def _roll_bounds(st: str, val: int, is88: bool) -> tuple[int, int, float]:
    if st in PLAIN_STATS:
        return max(1, math.ceil(val / (9 if is88 else 8))), max(1, val // (5 if is88 else 4)), 7.0 if is88 else 6.0
    if st == "CriticalHitChancePercent":
        return max(1, math.ceil(val / (6 if is88 else 5))), max(1, val // 3), 4.5 if is88 else 4.0
    if st == "CriticalHitDamagePercent":
        return max(1, math.ceil(val / (8 if is88 else 7))), max(1, val // 4), 6.0 if is88 else 5.5
    if st == "Speed":
        return max(1, math.ceil(val / (5 if is88 else 4))), max(1, round(val / 2.0)), 3.5 if is88 else 3.0
    if flat_m := {"Attack": (39.0, 45.0), "Defense": (31.0, 36.0), "Health": (174.0, 203.0)}.get(st):
        m = flat_m[1] if is88 else flat_m[0]
        r = max(1, round(val / m))
        return r, r, m
    return 1, 1, 1.0


def _distribute_rolls(substats: list[dict[str, Any]], is88: bool, max_rolls: int) -> None:
    meta, total = [], 0
    for sub in substats:
        s_min, s_max, multi = _roll_bounds(str(sub.get("type") or ""), sub["value"], is88)
        sub["rolls"] = s_min if (rr := sub.get("rolls")) is None else max(1, int(rr))
        total += sub["rolls"]
        meta.append((sub, s_max, multi))
    for _ in range(max(0, max_rolls - total)):
        best_sub, best_diff = None, -1e9
        for sub, s_max, multi in meta:
            if (
                sub["rolls"] < s_max
                and (diff := (sub["value"] - sub["rolls"] * multi) / (multi if multi > 1e-6 else 1e-6)) > best_diff
            ):
                best_diff, best_sub = diff, sub
        if best_sub is None:
            break
        best_sub["rolls"] += 1


def _compute_reforge_substats(item: dict[str, Any]) -> None:
    reforgeable, main = is_reforgeable(item), item.get("main") or {}
    try:
        mval = round(main.get("value"))
    except TypeError:
        mval = round(float(main.get("value") or 0))
    main["value"], main["reforgedValue"] = (
        mval,
        REFORGED_MAIN_VALUES.get(str(main.get("type") or ""), mval) if reforgeable else mval,
    )
    if not (substats := item.get("substats")):
        return
    for sub in substats:
        try:
            sub["value"] = round(sub.get("value"))
        except TypeError:
            sub["value"] = round(float(sub.get("value") or 0))
    _distribute_rolls(
        substats,
        int(item.get("level") or 0) == 88,
        _get_max_rolls(str(item.get("rank") or "Epic"), int(item.get("enhance") or 0)),
    )
    for sub in substats:
        sub["reforgedValue"] = (
            sub["value"] + _reforge_delta(str(sub.get("type") or ""), sub["rolls"]) if reforgeable else sub["value"]
        )


def calculate_wss_values(stats: dict[str, Any]) -> tuple[int, int, int, int]:
    spd2 = (stats.get("Speed") or 0) * 2.0
    dps = (
        (stats.get("AttackPercent") or 0)
        + spd2
        + (stats.get("CriticalHitDamagePercent") or 0) * _CD_W
        + (stats.get("CriticalHitChancePercent") or 0) * _CR_W
        + (stats.get("Attack") or 0) * _ATK_W
    )
    bulk = (
        (stats.get("DefensePercent") or 0)
        + (stats.get("HealthPercent") or 0)
        + (stats.get("Defense") or 0) * _DEF_W
        + (stats.get("Health") or 0) * _HP_W
    )
    return (
        round(dps + bulk + (stats.get("EffectResistancePercent") or 0) + (stats.get("EffectivenessPercent") or 0)),
        round(dps),
        round(bulk + (stats.get("EffectResistancePercent") or 0) + spd2),
        round(dps + bulk),
    )


def augment_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    zero_copy, sinfo, allowed_tbl = _ZERO_STATS.copy, _STAT_INFO, _ALLOWED_BY_MASK
    ref_main_get, max_r_get, gmask_get, sbit_get = (
        REFORGED_MAIN_VALUES.get,
        MAX_ROLLS_15.get,
        _GEAR_MASK.get,
        _STAT_BIT.get,
    )
    conv_meta, is_gav, is_conv, _round, _str, _int = (
        _CONV_META,
        _is_gaveleets_name,
        _is_conversion_name,
        round,
        str,
        int,
    )

    for item in items:
        ig = item.get
        sid = item["id"] = _str(iid) if (iid := ig("id")) else _str(uuid.uuid4())
        ig_id, eq_id = ig("ingameId"), ig("ingameEquippedId")
        item["ingameId"] = sid if ig_id is None else _str(ig_id)
        item["ingameEquippedId"] = (
            "undefined" if (not eq_id or (type(eq_id) is _str and not eq_id.strip())) else _str(eq_id)
        )
        enh, lvl = ig("enhance"), ig("level")
        enhance, level = (enh if type(enh) is _int else _int(enh or 0)), (lvl if type(lvl) is _int else _int(lvl or 0))
        item["enhance"], item["level"] = enhance, level
        rl, rl2, rs, rd = ig("locked"), ig("l"), ig("storage"), ig("disableMods")
        b1 = rl if (rl is True or rl is False) else (False if rl is None else _parse_bool_flag(rl, False))
        item["locked"] = (
            True
            if b1
            else (rl2 if (rl2 is True or rl2 is False) else (False if rl2 is None else _parse_bool_flag(rl2, False)))
        )
        item["storage"] = rs if (rs is True or rs is False) else (False if rs is None else _parse_bool_flag(rs, False))
        item["disableMods"] = (
            rd if (rd is True or rd is False) else (False if rd is None else _parse_bool_flag(rd, False))
        )

        if not (substats := ig("substats")):
            substats = item["substats"] = []
        if not (main := ig("main")):
            main = item["main"] = {"type": "Attack", "value": 0}
        gear, name = ig("gear") or "", ig("name") or ""
        if type(gear) is not _str:
            gear = _str(gear)
        if type(name) is not _str:
            name = _str(name)
        code_raw = ig("code")
        non_ref_code = bool(code_raw) and _str(code_raw).strip().lower().startswith("eus")
        known_non_special = not name or name == "Unknown"
        reforgeable = level == 85 and not non_ref_code and (known_non_special or not is_gav(name))
        try:
            mval = _round(main["value"])
        except (KeyError, TypeError):
            mval = _round(float(main.get("value") or 0))
        main_type = main["type"]
        main["value"], main["reforgedValue"] = mval, ref_main_get(main_type, mval) if reforgeable else mval

        if not known_non_special and gear in conv_meta and is_conv(gear, name):
            item["material"], item["convertable"] = "Conversion", 1
        elif reforgeable:
            item.setdefault("material", "Hunt")
            item["convertable"] = _int(ig("convertable") or 0)
        else:
            item.setdefault("material", "Unknown")
            item["convertable"] = 0

        aug: dict[str, Any] = zero_copy()
        aug["mainType"], aug["mainValue"] = main_type, mval
        ref: dict[str, Any] = zero_copy() if reforgeable else aug
        if reforgeable:
            ref["mainType"], ref["mainValue"] = main_type, main["reforgedValue"]
        mask, acc, aug_wss, total_r, need_dist = (
            sbit_get(main_type, 0) | gmask_get(gear, 0),
            [0.0, 0.0, 0.0, 0.0, 0.0],
            0.0,
            0,
            False,
        )
        max_rolls = max_r_get(ig("rank") or "Epic", 9) - (0 if enhance >= 15 else 5 - enhance // 3)

        for sub in substats:
            try:
                val = _round(sub["value"])
            except (KeyError, TypeError):
                val = _round(float(sub.get("value") or 0))
            sub["value"] = val
            try:
                if (r := sub["rolls"]) < 1:
                    r = sub["rolls"] = 1
                total_r += r
            except (KeyError, TypeError):
                if (rr := sub.get("rolls")) is None:
                    need_dist, r = True, 1
                else:
                    r = sub["rolls"] = max(1, _int(rr))
                    total_r += r
            st = sub["type"]
            aug[st] = val
            try:
                bit, w, bkt, rtbl = sinfo[st]
            except KeyError:
                sub["reforgedValue"] = val
                if reforgeable:
                    ref[st] = val
                continue
            try:
                if not sub["modified"]:
                    mask |= bit
            except KeyError:
                mask |= bit
            if reforgeable:
                rval = val + rtbl[6 if r > 6 else r]
                sub["reforgedValue"], ref[st] = rval, rval
                aug_wss += val * w
                acc[bkt] += rval * w
            else:
                sub["reforgedValue"] = val
                acc[bkt] += val * w

        if substats and (need_dist or total_r < max_rolls):
            _distribute_rolls(substats, level == 88, max_rolls)
            if reforgeable:
                acc = [0.0, 0.0, 0.0, 0.0, 0.0]
                for sub in substats:
                    st, val, r = sub["type"], sub["value"], sub["rolls"]
                    info = sinfo.get(st)
                    rval = val + info[3][6 if r > 6 else r] if info else val
                    sub["reforgedValue"], ref[st] = rval, rval
                    if info:
                        acc[info[2]] += rval * info[1]

        dps_s, spd2, bulk_s, res_s, eff_s = acc
        ref_wss = _round(dps_s + bulk_s + res_s + eff_s + spd2)
        item["augmentedStats"], item["reforgedStats"] = aug, (ref if reforgeable else aug.copy())
        item["allowedMods"], item["reforgeable"], item["upgradeable"] = (
            allowed_tbl[mask],
            (1 if reforgeable else 0),
            (1 if (reforgeable or enhance < 15) else 0),
        )
        item["wss"], item["reforgedWss"] = (_round(aug_wss) if reforgeable else ref_wss), ref_wss
        item["dpsWss"], item["supportWss"], item["combatWss"] = (
            _round(dps_s + spd2),
            _round(bulk_s + res_s + spd2),
            _round(dps_s + bulk_s + spd2),
        )
    return items


def augment_item(raw_item: dict[str, Any]) -> dict[str, Any]:
    return augment_items([raw_item])[0]


def is_live_export_payload(data: dict[str, Any]) -> bool:
    if "inventory" in data:
        return True
    heroes = data.get("heroes") or []
    return bool(
        (heroes and (isinstance(heroes[0].get("id"), int) or ("equipment" not in heroes[0] and "awaken" in heroes[0])))
        or ((items := data.get("items") or []) and "augmentedStats" not in items[0])
    )


def build_merge_heroes(raw_heroes: list[dict[str, Any]], catalog: GameCatalog) -> list[dict[str, Any]]:
    return [
        {"id": str(r.get("id")), "name": name, "stars": stars, "data": tpl}
        for r in raw_heroes
        for name, stars in ((str(r.get("name") or ""), int(r.get("stars") or 6)),)
        if (tpl := catalog.build_new_hero_template(name, hero_uuid=str(uuid.uuid4()), stars=stars)) is not None
    ]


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
    ignore_set, keep_set, discard_set = set(ignore_stats or ()), set(keep_stats), set(discard_stats)
    quality, grade, output = (
        max(0.0, min(float(roll_quality) / 100.0, 1.0)),
        ("greater" if str(mod_grade).lower() != "lesser" else "lesser"),
        [],
    )
    for item in items:
        item["modId"], item["upgradeable"] = item["id"], 0
        output.append(item)
        if item.get("disableMods") or int(item.get("enhance") or 0) != 15:
            continue
        substats = item.get("substats") or []
        existing, modded_idx = (
            {s["type"] for s in substats},
            next((i for i, s in enumerate(substats) if s.get("modified")), -1),
        )
        main_type, gear = item.get("main", {}).get("type", ""), item.get("gear", "")
        mod_table = MOD_VALUES[
            "reforged" if (is_reforgeable(item) or int(item.get("level") or 0) == 90) else "unreforged"
        ][grade]
        for idx, sub in enumerate(substats):
            st, is_mod, rolls = sub["type"], bool(sub.get("modified")), int(sub.get("rolls") or 1)
            if (
                st in ignore_set
                or (modded_idx > -1 and modded_idx != idx)
                or rolls > limit_rolls
                or (not is_mod and st not in discard_set and st not in keep_set)
            ):
                continue
            r_idx = max(0, min(rolls - 1, 5))
            for repl in keep_stats:
                if (
                    repl == main_type
                    or repl in ignore_set
                    or (gear == "Weapon" and "Defense" in repl)
                    or (gear == "Armor" and "Attack" in repl)
                    or (repl in existing and st != repl)
                    or (st in keep_set and keep_stat_options == "neverReplace" and not is_mod)
                ):
                    continue
                lo, hi = mod_table[repl][r_idx]
                val_q = round(lo + (hi - lo) * quality)
                if st == repl and int(sub.get("value") or 0) >= val_q:
                    continue
                orig_val, subs_copy = sub["value"], list(substats)
                subs_copy[idx] = {
                    **sub,
                    "originalType": st,
                    "originalValue": orig_val,
                    "type": repl,
                    "value": val_q,
                    "reforgedValue": val_q,
                    "modified": True,
                }
                output.append(
                    {
                        **item,
                        "substats": subs_copy,
                        "augmentedStats": {**item["augmentedStats"], st: 0, repl: val_q},
                        "reforgedStats": {**item["reforgedStats"], st: 0, repl: val_q},
                        "upgradeable": 1,
                        "modId": str(uuid.uuid4()),
                        "mod": {
                            "originalType": st,
                            "originalValue": orig_val,
                            "type": repl,
                            "value": val_q,
                            "index": idx,
                        },
                    }
                )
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
    if top_percent >= 100 or not any(float(v) != 0 for v in priorities.values()):
        return items
    pw = {k: float(priorities.get(k, 0) or 0) for k in ("atk", "hp", "def", "spd", "cr", "cd", "eff", "res")}
    b_atk, b_hp, b_def = (
        max(float(base_stats.get(k, d) or d), 1.0) for k, d in (("atk", 1000), ("hp", 5000), ("def", 600))
    )
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        s = (
            (item.get("reforgedStats") if predict_reforges else item.get("augmentedStats"))
            or item.get("augmentedStats")
            or {}
        )
        mt, mv = s.get("mainType"), float(s.get("mainValue", 0) or 0)

        def g(k: str) -> float:
            return float(s.get(k, 0)) + (mv if mt == k else 0.0)

        score = (
            (g("AttackPercent") + g("Attack") / b_atk * 100.0) / 8.0 * pw["atk"]
            + (g("HealthPercent") + g("Health") / b_hp * 100.0) / 8.0 * pw["hp"]
            + (g("DefensePercent") + g("Defense") / b_def * 100.0) / 8.0 * pw["def"]
            + g("Speed") / 4.0 * pw["spd"]
            + g("CriticalHitChancePercent") / 5.0 * pw["cr"]
            + g("CriticalHitDamagePercent") / 7.0 * pw["cd"]
            + g("EffectivenessPercent") / 8.0 * pw["eff"]
            + g("EffectResistancePercent") / 8.0 * pw["res"]
        )
        item["score"], item["priority"] = score, round(score)
        groups.setdefault(str(item.get("gear") or ""), []).append(item)
    return [
        it
        for gl in groups.values()
        for it in sorted(gl, key=lambda x: float(x.get("score", 0)), reverse=True)[
            : max(1, math.ceil((top_percent / 100.0) * len(gl)))
        ]
    ]
