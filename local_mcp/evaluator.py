"""Gear enhancement stop-loss (Track A ES + Track B speed + K1-K8), Lv85+15 reforge & Mod Gem evaluator (SSOT v2.2)."""

from __future__ import annotations

import datetime as dt
import json
import os
import statistics
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from local_mcp.augmenter import _is_conversion_name, _is_gaveleets_name, resolve_effective_level
from local_mcp.i18n import GameCatalog

DEFAULT_RULES_PATH: Path = Path(__file__).resolve().with_name("gear_rules.json")
_DEFAULT_RULES_STR: str = str(DEFAULT_RULES_PATH)
_ENV_DATA: dict[str, str] | None = getattr(os.environ, "_data", None)
_REQ_SECTIONS: tuple[str, ...] = (
    "rule_version",
    "game_baseline",
    "last_verified",
    "es_bonus_anchors",
    "flat_gs_divisors",
    "substat_gs_weights",
    "reforge_lv90_gains",
    "sets",
    "cohesive_clusters",
    "stage_thresholds",
    "track_b_speed_rules",
    "k_archetypes",
    "account_stages",
    "mod_gem",
)
_RULES_CACHE: dict[tuple[str, int, str], dict[str, Any]] = {}
_MEM_RULES_CACHE: dict[str, dict[str, Any]] = {}
_CLUSTER_LUT_CACHE: dict[Any, tuple[Any, ...]] = {}
_PROT_LUT_CACHE: dict[Any, tuple[Any, dict[str, int]]] = {}
_FAST_DEFAULT, _FAST_ENV = [0.0, 0, None], ["", 0.0, None]
(
    AVG_GS_PER_ROLL_85,
    AVG_GS_PER_ROLL_88,
    MIN_ITEMS_FOR_AUTO_CALIBRATION,
    REFORGE_MIN_ES_DEFAULT,
    REFORGE_MIN_SPEED_HARD_PROTECT,
) = 6.0, 6.8, 50, 80.0, 12

STAT_LIST: tuple[str, ...] = (
    "AttackPercent",
    "HealthPercent",
    "DefensePercent",
    "EffectivenessPercent",
    "EffectResistancePercent",
    "CriticalHitChancePercent",
    "CriticalHitDamagePercent",
    "Speed",
    "Attack",
    "Health",
    "Defense",
)
STAT_IDX, STAT_BIT = {s: i for i, s in enumerate(STAT_LIST)}, {s: 1 << i for i, s in enumerate(STAT_LIST)}
BIT_ATKP, BIT_HPP, BIT_DEFP, BIT_EFF, BIT_RES, BIT_CR, BIT_CD, BIT_SPD, BIT_ATK, BIT_HP, BIT_DEF = (
    1 << i for i in range(11)
)
FLAT_MASK, NON_FLAT_MASK, PERCENT_MAIN_MASK = (
    BIT_ATK | BIT_HP | BIT_DEF,
    (1 << 8) - 1,
    BIT_ATKP | BIT_HPP | BIT_DEFP | BIT_EFF | BIT_RES | BIT_CR | BIT_CD,
)
_MOD_TARGET_ORDER: tuple[int, ...] = (6, 5, 0, 1, 2, 3, 4, 7)
_AVAIL_ORDER: tuple[tuple[int, ...], ...] = tuple(
    tuple(ti for ti in _MOD_TARGET_ORDER if m & (1 << ti)) for m in range(256)
)
_MAIN_PCT_SLOT: dict[int, int] = {1 << i: i + 1 for i in range(7)}
FLAT_STATS, PERCENT_CORE_STATS = (
    {"Attack", "Defense", "Health"},
    {"AttackPercent", "DefensePercent", "HealthPercent", "EffectivenessPercent", "EffectResistancePercent"},
)
PERCENT_MAIN_STATS = PERCENT_CORE_STATS | {"CriticalHitChancePercent", "CriticalHitDamagePercent"}
NON_BOOTS_SLOTS, ALL_SLOTS = (
    ("Weapon", "Helmet", "Armor", "Necklace", "Ring"),
    ("Weapon", "Helmet", "Armor", "Necklace", "Ring", "Boots"),
)
_RIGHT_SLOTS, _FLAT_RIGHT_SLOTS, _WH_SLOTS, _LEFT_SLOTS = (
    frozenset(("Necklace", "Ring", "Boots")),
    frozenset(("Necklace", "Ring")),
    frozenset(("Weapon", "Helmet")),
    frozenset(("Weapon", "Helmet", "Armor")),
)
_OFFENSE_MOD_SETS = frozenset(
    ("DestructionSet", "CriticalSet", "AttackSet", "PenetrationSet", "FervorSet", "TorrentSet", "RageSet")
)
_TANK_MOD_SETS = frozenset(("HealthSet", "DefenseSet", "CounterSet", "LifestealSet", "ProtectionSet", "InjurySet"))
_ZERO_11: tuple[float, ...] = (0.0,) * 11
_ROLL_BOUNDS: tuple[tuple[int, ...] | None, ...] = ((8, 14, 20, 26, 32),) * 5 + (
    (5, 9, 13, 17, 21),
    (7, 13, 19, 25, 31),
    None,
    (47, 90, 135, 180, 225),
    (210, 410, 610, 810, 1010),
    (35, 68, 102, 135, 168),
)
_SROLL_85, _SROLL_88 = (
    (8.0, 8.0, 8.0, 8.0, 8.0, 5.0, 7.0, 5.0, 47.0, 210.0, 35.0),
    (9.0, 9.0, 9.0, 9.0, 9.0, 6.0, 8.0, 5.0, 50.0, 230.0, 38.0),
)

GEAR_ZH, RANK_ZH = (
    {"Weapon": "武器", "Helmet": "头盔", "Armor": "衣服", "Necklace": "项链", "Ring": "戒指", "Boots": "鞋子"},
    {"Epic": "红", "Heroic": "紫", "Rare": "蓝", "Good": "绿", "Normal": "白"},
)
STAT_ZH = {
    "AttackPercent": "攻击%",
    "HealthPercent": "生命%",
    "DefensePercent": "防御%",
    "Attack": "固定攻",
    "Health": "固定血",
    "Defense": "固定防",
    "Speed": "速度",
    "EffectResistancePercent": "效果抗性%",
    "CriticalHitChancePercent": "暴击率%",
    "CriticalHitDamagePercent": "暴击伤害%",
    "EffectivenessPercent": "效果命中%",
    "DualAttackChancePercent": "夹攻率%",
}
SET_EVAL_CATEGORY = {
    "SpeedSet": "全能高速",
    "ImmunitySet": "全能高价值",
    "WarfareSet": "先手开战",
    "AttackSet": "纯输出",
    "DestructionSet": "纯输出",
    "PenetrationSet": "高价值输出",
    "TorrentSet": "高价值输出",
    "FervorSet": "输出/全力",
    "RageSet": "异常爆发输出",
    "CriticalSet": "常规输出",
    "PursuitSet": "追击输出",
    "HealthSet": "常规坦辅",
    "DefenseSet": "常规坦辅",
    "ProtectionSet": "护盾坦辅",
    "CounterSet": "战士反击",
    "LifestealSet": "战士续航",
    "InjurySet": "战士重伤",
    "ReversalSet": "逆转反打",
    "RiposteSet": "反制战士",
    "RevengeSet": "复仇坦战",
    "HitSet": "常规命中",
    "ResistSet": "常规抗性",
    "WeakeningSet": "弱化控制",
    "UnitySet": "夹攻功能",
}
SPEED_CHASE_BONUS_SETS = {
    "SpeedSet": 12.0,
    "ImmunitySet": 6.0,
    "PenetrationSet": 6.0,
    "HitSet": 6.0,
    "TorrentSet": 5.0,
    "CriticalSet": 5.0,
    "WarfareSet": 6.0,
    "WeakeningSet": 5.0,
    "FervorSet": 5.0,
    "ReversalSet": 5.0,
    "RiposteSet": 4.5,
    "RevengeSet": 4.5,
    "HealthSet": 4.0,
    "ResistSet": 4.0,
    "UnitySet": 3.5,
    "PursuitSet": 4.0,
}
GOOD_RIGHT_MAINS = {
    "Necklace": {
        "CriticalHitDamagePercent",
        "CriticalHitChancePercent",
        "HealthPercent",
        "DefensePercent",
        "AttackPercent",
    },
    "Ring": {"AttackPercent", "HealthPercent", "DefensePercent", "EffectivenessPercent", "EffectResistancePercent"},
    "Boots": {"Speed", "AttackPercent", "HealthPercent", "DefensePercent"},
}
ARCHETYPES: list[dict[str, Any]] = [
    {
        "name": "输出(DPS)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "AttackPercent"},
        "Ring": {"AttackPercent"},
        "Boots": {"Speed", "AttackPercent"},
        "stats": {"AttackPercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},
        "weights": {
            "AttackPercent": 1.0,
            "CriticalHitChancePercent": 1.6,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 2.0,
            "Attack": 1.0 / 11.0,
        },
    },
    {
        "name": "血防双暴战士(HP/Def Bruiser)",
        "Necklace": {"CriticalHitChancePercent", "CriticalHitDamagePercent", "HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "stats": {"HealthPercent", "DefensePercent", "CriticalHitChancePercent", "CriticalHitDamagePercent", "Speed"},
        "weights": {
            "HealthPercent": 1.0,
            "DefensePercent": 0.95,
            "CriticalHitChancePercent": 1.6,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 1.8,
        },
    },
    {
        "name": "攻血核战士(Atk/HP Bruiser)",
        "Necklace": {"CriticalHitDamagePercent", "AttackPercent", "HealthPercent"},
        "Ring": {"AttackPercent", "HealthPercent"},
        "Boots": {"Speed", "AttackPercent", "HealthPercent"},
        "stats": {"AttackPercent", "HealthPercent", "DefensePercent", "CriticalHitDamagePercent", "Speed"},
        "weights": {
            "AttackPercent": 1.0,
            "HealthPercent": 0.95,
            "DefensePercent": 0.85,
            "CriticalHitDamagePercent": 1.14,
            "Speed": 1.8,
        },
    },
    {
        "name": "坦克/辅助(Tank/Support)",
        "Necklace": {"HealthPercent", "DefensePercent"},
        "Ring": {"HealthPercent", "DefensePercent", "EffectResistancePercent"},
        "Boots": {"Speed", "HealthPercent", "DefensePercent"},
        "stats": {"HealthPercent", "DefensePercent", "EffectResistancePercent", "Speed"},
        "weights": {
            "HealthPercent": 1.0,
            "DefensePercent": 1.0,
            "EffectResistancePercent": 1.0,
            "Speed": 2.0,
            "Health": 1.0 / 56.0,
            "Defense": 1.0 / 6.0,
        },
    },
    {
        "name": "高速控制(Debuff)",
        "Necklace": {"HealthPercent", "DefensePercent", "CriticalHitChancePercent", "AttackPercent"},
        "Ring": {"EffectivenessPercent", "HealthPercent", "AttackPercent"},
        "Boots": {"Speed"},
        "stats": {"Speed", "EffectivenessPercent", "HealthPercent", "DefensePercent", "AttackPercent"},
        "weights": {
            "Speed": 2.2,
            "EffectivenessPercent": 1.1,
            "HealthPercent": 0.85,
            "DefensePercent": 0.8,
            "AttackPercent": 0.7,
        },
    },
]
_ARCH_MAINS = tuple({g: frozenset(a[g]) for g in ("Necklace", "Ring", "Boots")} for a in ARCHETYPES)
_ARCH_NAMES = tuple(a["name"] for a in ARCHETYPES)
_INV11, _INV56, _INV6 = 1.0 / 11.0, 1.0 / 56.0, 1.0 / 6.0
_FRIBBELS_MOD_HINT = "可联动 fribbels_optimize(use_substat_mods=True) 在全员配装时自动模拟上级变换石增益"
_EMPTY_MOD_BASE: dict[str, Any] = {
    "eligible": False,
    "recommended": False,
    "high_mod_potential": False,
    "range_tier": "unreforged",
    "locked_to_modified_slot": False,
    "modified_slot_index": None,
    "source_index": None,
    "source_stat": "",
    "source_stat_zh": "",
    "source_value": 0.0,
    "source_rolls": 0,
    "target_stat": "",
    "target_stat_zh": "",
    "expected_range": None,
    "expected_value": 0.0,
    "tier": "none",
    "tier_label": "",
    "pre_mod_effective_gs": 0.0,
    "post_mod_effective_gs": 0.0,
    "effective_gs_gain": 0.0,
    "pre_mod_total_gs": 0.0,
    "post_mod_total_gs": 0.0,
    "net_total_gs_delta": 0.0,
    "post_mod_reforged_es": 0.0,
    "warning": "",
    "suggestion": "",
    "fribbels_hint": _FRIBBELS_MOD_HINT,
}
_MOD_COPY_KEYS = (
    "range_tier",
    "source_stat",
    "source_stat_zh",
    "source_rolls",
    "target_stat",
    "target_stat_zh",
    "expected_range",
    "expected_value",
    "pre_mod_effective_gs",
    "post_mod_effective_gs",
    "effective_gs_gain",
    "net_total_gs_delta",
    "post_mod_reforged_es",
    "high_mod_potential",
    "tier",
    "tier_label",
    "suggestion",
    "fribbels_hint",
)
_SPD_COPY_KEYS = (
    "tier",
    "action",
    "speed_score",
    "speed_roll_chances",
    "max_possible_spd_15",
    "max_possible_reforged_spd",
    "reason",
)


def _mask(stats: Any) -> int:
    m = 0
    for s in stats:
        m |= STAT_BIT.get(s, 0)
    return m


def resolve_gear_rules_path(path: str | os.PathLike[str] | None = None) -> tuple[Path, str]:
    if path is not None and str(path).strip():
        return Path(path).expanduser().resolve(), "param"
    ep = os.environ.get("E7_GEAR_RULES_PATH", "").strip()
    return (Path(ep).expanduser().resolve(), "env") if ep else (DEFAULT_RULES_PATH, "bundled")


def _validate_rules(data: Any, src: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"gear_rules.json 根节点必须为 JSON 对象: {src}")
    if miss := [k for k in _REQ_SECTIONS if k not in data]:
        raise ValueError(f"gear_rules.json 缺少必需字段 {miss}: {src}")
    return data


def load_gear_rules(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    resolved, _ = resolve_gear_rules_path(path)
    if not resolved.is_file():
        raise FileNotFoundError(
            f"未找到装备规则真源 JSON：{resolved}\n请检查文件是否存在，或正确设置环境变量 E7_GEAR_RULES_PATH。"
        )
    _FAST_DEFAULT[0] = _FAST_ENV[1] = 0.0
    return _validate_rules(json.loads(resolved.read_text(encoding="utf-8")), str(resolved))


def _ensure_prot_luts(b: dict[str, Any]) -> tuple[Any, ...]:
    if (luts := b["prot_luts"]) is not None:
        return luts
    c_masks, prot_map = b["_c_masks"], b["mod_gem_set_protected_mask"]
    ck = (c_masks, tuple(sorted(prot_map.items())))
    if (hit := _PROT_LUT_CACHE.get(ck)) is not None:
        b["prot_luts"], b["set_prot_pid"] = hit
        return hit[0]
    c_by_main = b["clusters_by_main"]
    uniq_prots = sorted({0, *(pm for pm in prot_map.values() if not (pm & FLAT_MASK))})
    prot_pid = {pm: pid for pid, pm in enumerate(uniq_prots)}
    spid = {sn: prot_pid.get(pm, -1) for sn, pm in prot_map.items()}
    out = []
    for pm in uniq_prots:
        lut: list[tuple[tuple[tuple[int, int, float], ...], int]] = [((), 0)] * 2048
        for nf in range(256):
            pp = nf & pm
            for ms in range(8):
                if not (cms := c_by_main[ms]):
                    continue
                scored = sorted(
                    (
                        (ci, cm, float((nf & cm).bit_count() * 100 + ((pp & cm).bit_count() * 120 if pp else 0)))
                        for ci, cm in cms
                    ),
                    key=lambda x: x[2],
                    reverse=True,
                )
                mx = scored[0][2]
                cand = tuple(x for x in scored if x[2] >= mx - 149.0)
                lut[(nf << 3) | ms] = (cand, cand[0][1] if (len(cand) == 1 or cand[0][2] - cand[1][2] >= 100.0) else 0)
        out.append(tuple(lut))
    res = (tuple(out), spid)
    if len(_PROT_LUT_CACHE) >= 8:
        _PROT_LUT_CACHE.clear()
    _PROT_LUT_CACHE[ck] = res
    b["prot_luts"], b["set_prot_pid"] = res
    return res[0]


def _compile_rules_bundle(raw: dict[str, Any], resolved_path: str, source: str) -> dict[str, Any]:
    sets_cfg, sc_cuts = raw["sets"], raw["sets"]["scarcity_cuts"]
    set_zh = dict(sets_cfg["zh"])
    es_anc = {int(lv): tuple(float(v) for v in vals) for lv, vals in raw["es_bonus_anchors"].items()}
    es_sorted = tuple(sorted(es_anc.items(), key=lambda kv: kv[0], reverse=True))
    es_min_lv, es_min_sc = min(es_anc), float(raw.get("es_below_70_min_scale", 0.45))
    w_d = {k: float(v) for k, v in raw["substat_gs_weights"].items()}
    d_d = {k: float(v) for k, v in raw["flat_gs_divisors"].items()}
    w_t, d_t = (
        tuple(w_d.get(STAT_LIST[i], 0.0) for i in range(8)),
        tuple(d_d.get(STAT_LIST[i], 0.0) for i in range(8, 11)),
    )
    es_cache: dict[tuple[int, int], float] = {}
    for lv in (56, 70, 71, 75, 78, 80, 82, 85, 88, 90):
        anc = next((a for t, a in es_sorted if lv >= t), None) or tuple(
            round(x * max(es_min_sc, lv / float(es_min_lv)), 2) for x in es_anc[es_min_lv]
        )
        for enh in range(16):
            i, rem = divmod(enh, 3)
            es_cache[(lv, enh)] = (
                float(anc[min(i, 5)]) if (i >= 5 or rem == 0) else anc[i] + (anc[i + 1] - anc[i]) * (rem / 3.0)
            )

    ref_g_t = tuple(
        tuple(int(raw["reforge_lv90_gains"].get(st, {}).get(str(r), 0)) for r in range(7)) for st in STAT_LIST
    )
    stat_info = {
        st: (i, 1 << i, w_t[i] if i < 8 else d_t[i - 8], i >= 8, ref_g_t[i], _SROLL_85[i], _SROLL_88[i])
        for i, st in enumerate(STAT_LIST)
    }
    clusters = tuple(set(c["stats"]) for c in raw["cohesive_clusters"])
    c_masks = tuple(_mask(c) for c in clusters)
    cm_order = {
        cm: tuple(STAT_IDX[s] for s in c["stats"] if s in STAT_IDX and STAT_IDX[s] < 8)
        for cm, c in zip(c_masks, raw["cohesive_clusters"])
    }
    quartet = set(
        raw.get(
            "pure_support_quartet",
            ("HealthPercent", "DefensePercent", "EffectivenessPercent", "EffectResistancePercent"),
        )
    )
    qm = _mask(quartet)
    if (clut := _CLUSTER_LUT_CACHE.get((c_masks, qm))) is None:
        qm_spd = qm | BIT_SPD
        c_by_main = tuple(
            tuple((ci, cm) for ci, cm in enumerate(c_masks) if ms == 0 or (cm & (1 << (ms - 1)))) for ms in range(8)
        ) + ((),)
        ai, nf3, p0l = [False] * 2048, [False] * 2048, [False] * 2048
        for nf in range(256):
            bc, has_q = nf.bit_count(), (nf & qm) == qm
            for ms in range(8):
                ix, cms = (nf << 3) | ms, c_by_main[ms]
                if cms:
                    mx = max((nf & cm).bit_count() for _, cm in cms)
                    if nf and mx == bc:
                        ai[ix] = True
                        if bc >= 3:
                            nf3[ix] = True
                    if (has_q and (ms == 0 or bool(qm_spd & (1 << (ms - 1))))) or (bc >= 3 and mx >= 3):
                        p0l[ix] = True
                elif has_q and (ms == 0 or bool(qm_spd & (1 << (ms - 1)))):
                    p0l[ix] = True
        clut = (c_by_main, tuple(ai), tuple(nf3), tuple(p0l))
        if len(_CLUSTER_LUT_CACHE) >= 16:
            _CLUSTER_LUT_CACHE.clear()
        _CLUSTER_LUT_CACHE[(c_masks, qm)] = clut
    c_by_main, all_in_lut, nf3_lut, p0_lut = clut

    mg = raw["mod_gem"]
    mr = mg.get("min_reserve") or {}
    prot_map = {sn: _mask(s) for sn, s in mg.get("set_protected_stats", {}).items()}
    set_c_bonus = {
        sn: tuple(
            (6.0 if sn in _OFFENSE_MOD_SETS and (cm & (BIT_CD | BIT_ATKP)) else 0.0)
            + (4.0 if sn in _TANK_MOD_SETS and (cm & (BIT_HPP | BIT_DEFP)) else 0.0)
            + (12.0 if sn in ("HitSet", "WeakeningSet") and (cm & BIT_EFF) else 0.0)
            + (12.0 if sn == "ResistSet" and (cm & BIT_RES) else 0.0)
            for cm in c_masks
        )
        for sn in set_zh
    }
    st_cfg, tb, kc = raw["stage_thresholds"], raw["track_b_speed_rules"], raw["k_archetypes"]
    e88_g = {int(k): float(v) for k, v in st_cfg["epic_88_plus"]["green"].items()}
    kcc = {int(k): float(v) for k, v in kc["common"]["core_cuts"].items()}
    k_arr = tuple(kcc.get(s, kcc[max((k for k in kcc if k <= s), default=min(kcc))]) for s in range(16))
    k1, k2, k3, k4, k5, k6, k7, k8 = (kc[f"K{i}"] for i in range(1, 9))
    k8_le9, k8_gt9 = (
        tuple(float(k8["thresholds_le_9"][x]) for x in ("pct", "cd", "cr", "spd")),
        tuple(float(k8["thresholds_gt_9"][x]) for x in ("pct", "cd", "cr", "spd")),
    )
    k_fast = (
        int(kc["common"]["min_stage"]),
        bool(kc["common"].get("require_yellow_es", True)),
        k_arr,
        min(k8_le9[0], k8_le9[1] * w_t[6], k8_le9[2] * w_t[5], k8_le9[3] * w_t[7]) - 0.5,
        (
            k1["label"],
            bool(k1.get("cr_must_be_zero", True)),
            float(k1["sum_min_base"]),
            float(k1["sum_min_core_offset"]),
            frozenset(k1["excluded_sets"]),
            frozenset(k1["excluded_right_mains"]),
        ),
        (
            k2["label"],
            bool(k2.get("cr_must_be_zero", True)),
            bool(k2.get("cd_must_be_zero", True)),
            float(k2["support_sum_min"]),
            frozenset(k2["excluded_sets"]),
            frozenset(k2["excluded_right_mains"]),
        ),
        (
            k3["label"],
            bool(k3.get("atk_must_be_zero", True)),
            float(k3["crit_score_min"]),
            frozenset(k3["excluded_sets"]),
            frozenset(k3["excluded_right_mains"]),
        ),
        (
            k4["label"],
            float(k4["crit_score_min"]),
            float(k4["tank_sum_min"]),
            frozenset(k4["excluded_sets"]),
            frozenset(k4["excluded_right_mains"]),
            frozenset(k4["tank_only_excluded_right_mains"]),
        ),
        (
            k5["label"],
            float(k5["min_spd"]),
            float(k5["min_atk"]),
            float(k5["min_crit_score"]),
            frozenset(k5["excluded_sets"]),
            frozenset(k5["excluded_right_mains"]),
        ),
        (
            k6["label"],
            float(k6["secondary_min"]),
            tuple(STAT_IDX[s] for s in k6["secondary_stats"] if s in STAT_IDX),
            frozenset(k6["excluded_sets"]),
            frozenset(k6["excluded_right_mains"]),
        ),
        (k7["label"], frozenset(k7["allowed_sets"]), float(k7["bulk_sum_min"]), frozenset(k7["allowed_right_mains"])),
        (k8["label"], k8_le9, k8_gt9),
    )
    rq = float(mg.get("expected_roll_quality", 0.50))
    rr_raw, ur_raw = (
        mg.get("reforged_greater_ranges") or mg.get("greater_ranges") or {},
        mg.get("unreforged_greater_ranges") or mg.get("reforged_greater_ranges") or mg.get("greater_ranges") or {},
    )

    def _pre(rt: dict[str, Any]) -> tuple[tuple[Any, ...], ...]:
        return tuple(
            tuple(
                None
                if r == 0 or str(r) not in rt.get(STAT_LIST[i], {})
                else (
                    (lo := int(rt[STAT_LIST[i]][str(r)][0])),
                    (hi := int(rt[STAT_LIST[i]][str(r)][1])),
                    (ev := round(lo + (hi - lo) * rq, 1)),
                    ev * w_t[i],
                )
                for r in range(7)
            )
            for i in range(8)
        )

    tc = mg["roll_efficiency_tiers"]
    return {
        "source": source,
        "rule_version": str(raw["rule_version"]),
        "game_baseline": str(raw["game_baseline"]),
        "last_verified": str(raw["last_verified"]),
        "herodata_stale_days": int(raw.get("herodata_stale_days", 30)),
        "set_zh": set_zh,
        "known_sets": frozenset(set_zh),
        "stat_info": stat_info,
        "_c_masks": c_masks,
        "pure_offense_sets": frozenset(sets_cfg["pure_offense_conflict"]),
        "pure_offense_mains": frozenset(
            sets_cfg.get("pure_offense_conflict_mains", ("EffectResistancePercent", "EffectivenessPercent"))
        ),
        "torrent_mains": frozenset(sets_cfg.get("torrent_conflict_mains", ("HealthPercent", "DefensePercent"))),
        "relaxed_plus0_sets": frozenset(sets_cfg["relaxed_plus0"]),
        "default_scarce_sets": frozenset(sets_cfg["default_scarce"]),
        "scarce_set_total_cut": int(sc_cuts["scarce_set_total"]),
        "scarce_slot_set_cut": int(sc_cuts["scarce_slot_set"]),
        "abundant_set_total_cut": int(sc_cuts["abundant_set_total"]),
        "scarce_yellow_tolerance": float(sc_cuts.get("scarce_yellow_tolerance", 1.0)),
        "cohesive_clusters": clusters,
        "clusters_by_main": c_by_main,
        "cm_order": cm_order,
        "prot_luts": None,
        "set_prot_pid": {},
        "all_in_lut": all_in_lut,
        "nf3_lut": nf3_lut,
        "p0_lut": p0_lut,
        "set_c_bonus": set_c_bonus,
        "pure_support_quartet": quartet,
        "pure_support_mask": qm,
        "es_bonus_anchors": es_anc,
        "es_sorted": es_sorted,
        "es_min_lv": es_min_lv,
        "es_lv90_p15": float(es_anc[90][5]),
        "es_below_70_min_scale": es_min_sc,
        "es_main_cache": es_cache,
        "flat_gs_divisors": d_d,
        "substat_gs_weights": w_d,
        "w_tuple": w_t,
        "d_tuple": d_t,
        "reforge_gains_tuple": ref_g_t,
        "heroic_green": {int(k): float(v) for k, v in st_cfg["heroic"]["green"].items()},
        "heroic_yellow": {int(k): float(v) for k, v in st_cfg["heroic"]["yellow"].items()},
        "epic88_green": e88_g,
        "epic88_yellow": {int(k): float(v) for k, v in st_cfg["epic_88_plus"]["yellow"].items()},
        "epic88_single_flat_plus0": float(st_cfg["epic_88_plus"].get("single_flat_plus0", e88_g[0] + 2.0)),
        "epic85_green": {int(k): float(v) for k, v in st_cfg["epic_85"]["green"].items()},
        "epic85_yellow": {int(k): float(v) for k, v in st_cfg["epic_85"]["yellow"].items()},
        "epic85_p0": {k: float(v) for k, v in st_cfg["epic_85"]["plus0_base"].items()},
        "track_b_exclude_slots": frozenset(tb.get("exclude_slots", ["Boots"])),
        "track_b_plus0": tb["plus0"],
        "track_b_flat_right": tb["flat_right"],
        "track_b_mid": {g: {int(k): int(v) for k, v in tbl.items()} for g, tbl in tb["mid_stages"].items()},
        "k_fast": k_fast,
        "account_stages": raw["account_stages"],
        "mod_gem": mg,
        "mg_ref_pre": _pre(rr_raw),
        "mg_unref_pre": _pre(ur_raw),
        "mr_default": max(0, int(mr.get("default", 0))),
        "mr_core": {k: max(0, int(v)) for k, v in (mr.get("core_stats") or {}).items()},
        "mod_gem_forbidden_mask": {sl: _mask(s) for sl, s in mg.get("slot_forbidden_stats", {}).items()},
        "mod_gem_set_protected_mask": prot_map,
        "mg_params": (
            bool(mg.get("allow_speed_target_default", False)),
            float(mg.get("min_effective_gs_gain", 4.0)),
            float(mg.get("min_net_total_gs_delta", -2.0)),
            float(mg.get("min_remod_net_total_gs_delta", 3.0)),
            float(mg.get("min_remod_speed_gain", 1.5)),
            float(tc["2"].get("min_gs_for_roll2", 58.0)),
            int(tc["2"].get("min_spd_for_roll2", 14)),
            float(mg.get("min_p15_gs_for_top_list", 55.0)),
            int(mg.get("min_p15_spd_for_top_list", 13)),
        ),
        "default_profiles": {},
    }


def _default_profile(b: dict[str, Any], stage: str) -> dict[str, Any]:
    dp = b["default_profiles"]
    st = stage if stage in b["account_stages"]["stages"] else "mid_late"
    if st not in dp:
        dp[st] = build_account_profile([], stage_override=st, rules={"_compiled_bundle": b})
    return dp[st]


def _get_rules_bundle(
    rules: dict[str, Any] | None = None, path: str | os.PathLike[str] | None = None
) -> dict[str, Any]:
    if rules is not None:
        if "_compiled_bundle" in rules:
            return rules["_compiled_bundle"]
        sig = json.dumps(rules, separators=(",", ":"), sort_keys=True)
        if (hit := _MEM_RULES_CACHE.get(sig)) is not None:
            return hit
        b = _compile_rules_bundle(_validate_rules(rules, "<in-memory>"), "<in-memory>", "memory")
        if len(_MEM_RULES_CACHE) >= 16:
            _MEM_RULES_CACHE.clear()
        _MEM_RULES_CACHE[sig] = b
        return b
    if path is None:
        env_raw = _ENV_DATA.get("E7_GEAR_RULES_PATH") if _ENV_DATA is not None else os.environ.get("E7_GEAR_RULES_PATH")
        if not env_raw or not env_raw.strip():
            now = time.monotonic()
            if _FAST_DEFAULT[2] is not None and (now - _FAST_DEFAULT[0]) < 1.0:
                return _FAST_DEFAULT[2]
            try:
                mtime_ns = os.stat(_DEFAULT_RULES_STR).st_mtime_ns
            except OSError as exc:
                raise FileNotFoundError(
                    f"未找到装备规则真源 JSON：{_DEFAULT_RULES_STR}\n请检查文件是否存在，或正确设置环境变量 E7_GEAR_RULES_PATH。"
                ) from exc
            if _FAST_DEFAULT[2] is not None and _FAST_DEFAULT[1] == mtime_ns:
                _FAST_DEFAULT[0] = now
                return _FAST_DEFAULT[2]
            b = _compile_rules_bundle(
                _validate_rules(json.loads(DEFAULT_RULES_PATH.read_text(encoding="utf-8")), _DEFAULT_RULES_STR),
                _DEFAULT_RULES_STR,
                "bundled",
            )
            _FAST_DEFAULT[:] = [now, mtime_ns, b]
            return b
        env_str, now = env_raw.strip(), time.monotonic()
        if _FAST_ENV[2] is not None and _FAST_ENV[0] == env_str and (now - _FAST_ENV[1]) < 0.25:
            return _FAST_ENV[2]
        resolved, source = Path(env_str).expanduser().resolve(), "env"
    else:
        resolved, source, env_str, now = *resolve_gear_rules_path(path), "", 0.0
    rstr = str(resolved)
    try:
        mtime_ns = os.stat(rstr).st_mtime_ns
    except OSError as exc:
        raise FileNotFoundError(
            f"未找到装备规则真源 JSON：{resolved}\n请检查文件是否存在，或正确设置环境变量 E7_GEAR_RULES_PATH。"
        ) from exc
    if not resolved.is_file():
        raise FileNotFoundError(
            f"未找到装备规则真源 JSON：{resolved}\n请检查文件是否存在，或正确设置环境变量 E7_GEAR_RULES_PATH。"
        )
    key = (rstr, mtime_ns, source)
    if (cached := _RULES_CACHE.get(key)) is None:
        cached = _compile_rules_bundle(
            _validate_rules(json.loads(resolved.read_text(encoding="utf-8")), rstr), rstr, source
        )
        _RULES_CACHE.clear()
        _RULES_CACHE[key] = cached
    if source == "env" and env_str:
        _FAST_ENV[:] = [env_str, now, cached]
    return cached


def get_herodata_stale_days(
    *, rules: dict[str, Any] | None = None, rules_path: str | os.PathLike[str] | None = None
) -> int:
    return int(_get_rules_bundle(rules, rules_path)["herodata_stale_days"])


def get_mod_gem_min_reserve(
    stat: str, *, rules: dict[str, Any] | None = None, rules_path: str | os.PathLike[str] | None = None
) -> int:
    b = _get_rules_bundle(rules, rules_path)
    return int(b["mr_core"].get(stat, b["mr_default"]))


def _as_bool(val: Any) -> bool:
    if type(val) is bool:
        return val
    return (
        bool(val)
        if isinstance(val, (int, float))
        else (isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"))
    )


def is_locked(item: dict[str, Any]) -> bool:
    v = item.get("locked")
    if v is True or (v and v is not False and _as_bool(v)):
        return True
    v2 = item.get("l")
    return True if v2 is True else (bool(_as_bool(v2)) if (v2 and v2 is not False) else False)


_HUNT_CODE_PREFIXES: tuple[str, ...] = (
    "ecw6",
    "edw6",
    "ecg6",
    "edg6",
    "ecb6",
    "edb6",
    "ecq6",
    "edq6",
    "ecd6",
    "edd6",
)


def _detect_material(item: dict[str, Any], gear: str, reforgeable: bool) -> str:
    if (name := str(item.get("name") or "")) and _is_conversion_name(gear, name):
        return "Conversion"
    if code := str(item.get("code") or "").strip().lower():
        if code.startswith("eal85"):
            return "Conversion"
        if code.startswith("ecp6") or code.endswith("_chaos"):
            return "Otherworld"
        if code.startswith(_HUNT_CODE_PREFIXES):
            return "Hunt"
    return (
        (item["material"] if item["material"] is not None else "Hunt")
        if "material" in item
        else ("Hunt" if reforgeable else "Unknown")
    )


def _main_es_slow(lv: int, enh: int, b: dict[str, Any]) -> float:
    enh = 0 if enh < 0 else (15 if enh > 15 else int(enh))
    anc = next((a for t, a in b["es_sorted"] if lv >= t), None) or tuple(
        round(x * max(b["es_below_70_min_scale"], lv / float(b["es_min_lv"])), 2)
        for x in b["es_bonus_anchors"][b["es_min_lv"]]
    )
    i, rem = divmod(enh, 3)
    res = b["es_main_cache"][(lv, enh)] = (
        float(anc[min(i, 5)]) if (i >= 5 or rem == 0) else anc[i] + (anc[i + 1] - anc[i]) * (rem / 3.0)
    )
    return res


def _est_rolls(sidx: int, val: float) -> int:
    if sidx == 7:
        return 1 if val <= 4 else (2 if val <= 7 else (3 if val <= 11 else (4 if val <= 14 else 5)))
    if 0 <= sidx < 11 and (bnds := _ROLL_BOUNDS[sidx]):
        for i, bnd in enumerate(bnds, 1):
            if val <= bnd:
                return i
        return 6
    return 1


def _stat_gs(stype: str, val: float, b: dict[str, Any]) -> float:
    if stype in (w := b["substat_gs_weights"]):
        return val * w[stype]
    return (
        val / b["flat_gs_divisors"][stype]
        if stype in b["flat_gs_divisors"] and b["flat_gs_divisors"][stype] > 0
        else 0.0
    )


def _raw_calc_gs(item: dict[str, Any], w: dict[str, Any], d: dict[str, Any]) -> float:
    tot = 0.0
    if isinstance(subs := item.get("substats"), list) and subs:
        for s in subs:
            if not (st := s.get("type")):
                continue
            v = float(s.get("value") or 0)
            tot += v * float(w[st]) if st in w else (v / float(d[st]) if st in d and float(d[st]) > 0 else 0.0)
    elif isinstance(aug := item.get("augmentedStats"), dict):
        for st, rv in aug.items():
            if isinstance(rv, (int, float)):
                tot += (
                    float(rv) * float(w[st])
                    if st in w
                    else (float(rv) / float(d[st]) if st in d and float(d[st]) > 0 else 0.0)
                )
    return round(tot, 1)


def _parse_item(item: dict[str, Any], b: dict[str, Any], default_gear: str, need_mod: bool) -> tuple[Any, ...]:
    try:
        raw_lv, rank, enh = item["level"] or 0, item["rank"] or "Epic", item["enhance"] or 0
        gear, set_en, main, substats = item["gear"] or default_gear, item["set"] or "", item["main"], item["substats"]
        main_type = main["type"] if main else ""
    except (KeyError, TypeError):
        ig = item.get
        raw_lv, rank, enh = ig("level") or 0, ig("rank") or "Epic", ig("enhance") or 0
        gear, set_en, main, substats = ig("gear") or default_gear, ig("set") or "", ig("main"), ig("substats")
        main_type = (main.get("type") or "") if main else ""

    eff_lv, lv_corr = (
        resolve_effective_level(item) if raw_lv == 56 else (raw_lv if type(raw_lv) is int else int(raw_lv), False)
    )
    if type(enh) is not int:
        enh = int(enh)
    stage = 15 if enh >= 15 else (0 if enh <= 0 else (12 if enh >= 12 else (enh // 3) * 3))
    main_bit = STAT_BIT.get(main_type, 0)
    mslot = 0 if (gear not in _RIGHT_SLOTS or main_bit == BIT_SPD) else _MAIN_PCT_SLOT.get(main_bit, 8)
    lk = item.get("locked")
    locked = (
        True
        if (lk is True or (lk and lk is not False and _as_bool(lk)))
        else (
            True if (lk2 := item.get("l")) is True else (bool(_as_bool(lk2)) if (lk2 and lk2 is not False) else False)
        )
    )
    reforgeable = (
        eff_lv == 85
        and raw_lv == 85
        and (not (nm := item.get("name")) or not _is_gaveleets_name(str(nm)))
        and ((rf_f := item.get("reforgeable")) is None or rf_f is True or rf_f == 1 or _as_bool(rf_f))
    )
    ref_now = reforgeable and enh == 15

    sinfo_get, hi88 = b["stat_info"].get, eff_lv >= 88
    vals = [0.0] * 11
    sub_mask = nf_mask = unk_nf = flat_cnt = eff_rolls = res_rolls = ff_rolls = 0
    gs_raw = nf_gs_raw = ref_gs_raw = spd_f = ref_spd_f = 0.0
    spd_exp = mod_slot = None
    eff_raw: Any = 0
    res_raw: Any = 0
    has_dup = False
    subs_info: list[tuple[int, str, int, int, float, float, int]] | None = (
        [] if (need_mod and enh >= 9 and eff_lv >= 85 and (rank == "Epic" or rank == "Heroic")) else None
    )

    if type(substats) is list and substats:
        for idx, sub in enumerate(substats):
            try:
                st, val = sub["type"], sub["value"] or 0
            except KeyError:
                st, val = sub.get("type"), sub.get("value") or 0
            if not st:
                if subs_info is not None:
                    if (
                        mod_slot is None
                        and (mf := sub.get("modified"))
                        and (mf is True or (mf is not False and _as_bool(mf)))
                    ):
                        mod_slot = idx
                    subs_info.append(
                        (
                            idx,
                            "",
                            -1,
                            0,
                            float(val),
                            0.0,
                            max(1, int(rr0)) if (rr0 := sub.get("rolls")) is not None else 1,
                        )
                    )
                continue
            info, raw_r = sinfo_get(st), sub.get("rolls")
            if info is not None:
                sidx, bit, wd, is_flat, r_tbl, sr85, sr88 = info
                if sub_mask & bit:
                    has_dup = True
                sub_mask |= bit
                vals[sidx] += val
                if not is_flat:
                    nf_mask |= bit
                    g = val * wd
                    nf_gs_raw += g
                    if sidx == 7:
                        spd_f += val
                        if raw_r is not None:
                            spd_exp = raw_r if type(raw_r) is int else int(raw_r)
                    elif sidx == 3:
                        eff_raw, eff_rolls = (
                            val,
                            (
                                (raw_r if raw_r > 1 else 1)
                                if raw_r is not None
                                else (2 if val > (sr88 if hi88 else sr85) else 1)
                            ),
                        )
                    elif sidx == 4:
                        res_raw, res_rolls = (
                            val,
                            (
                                (raw_r if raw_r > 1 else 1)
                                if raw_r is not None
                                else (2 if val > (sr88 if hi88 else sr85) else 1)
                            ),
                        )
                else:
                    flat_cnt += 1
                    g = val / wd if wd > 0 else 0.0
                    if flat_cnt == 1:
                        ff_rolls = (
                            (raw_r if raw_r > 1 else 1)
                            if raw_r is not None
                            else (2 if val > (sr88 if hi88 else sr85) else 1)
                        )
                gs_raw += g
                if ref_now:
                    rr = (
                        (1 if raw_r < 1 else (6 if raw_r > 6 else raw_r))
                        if raw_r is not None
                        else _est_rolls(sidx, val)
                    )
                    nv = val + r_tbl[rr]
                    ref_gs_raw += (nv / wd if wd > 0 else 0.0) if is_flat else (nv * wd)
                    if sidx == 7:
                        ref_spd_f += nv
            else:
                sidx, bit, unk_nf = -1, 0, unk_nf + 1
                g = _stat_gs(str(st), float(val), b)
                gs_raw += g
                if ref_now:
                    ref_gs_raw += g
            if subs_info is not None:
                if (
                    mod_slot is None
                    and (mf := sub.get("modified"))
                    and (mf is True or (mf is not False and _as_bool(mf)))
                ):
                    mod_slot = idx
                subs_info.append(
                    (
                        idx,
                        st,
                        sidx,
                        bit,
                        float(val),
                        g,
                        (raw_r if raw_r > 1 else 1) if raw_r is not None else _est_rolls(sidx, val),
                    )
                )
        if has_dup:
            w_t, d_t = b["w_tuple"], b["d_tuple"]
            gs_raw = sum(
                (vals[i] * w_t[i] if i < 8 else (vals[i] / d_t[i - 8] if d_t[i - 8] > 0 else 0.0))
                for i in range(11)
                if vals[i]
            )
    elif type(aug := item.get("augmentedStats")) is dict and aug:
        for st, rv in aug.items():
            if type(rv) is int or type(rv) is float:
                if (info := sinfo_get(st)) is not None:
                    sidx, _, wd, is_flat, _, _, _ = info
                    vals[sidx] = float(rv)
                    gs_raw += (rv / wd if wd > 0 else 0.0) if is_flat else (rv * wd)
                    if sidx == 7:
                        spd_f = float(rv)
                else:
                    gs_raw += _stat_gs(str(st), float(rv), b)

    gs = round(gs_raw, 1)
    me = b["es_main_cache"].get((eff_lv, enh))
    es = round(gs + (me if me is not None else _main_es_slow(eff_lv, enh, b)), 1)
    spd_i = spd_f if type(spd_f) is int else int(round(spd_f))
    if ref_now:
        ref_gs, ref_es, ref_spd = (
            round(ref_gs_raw, 1),
            round(round(ref_gs_raw, 1) + b["es_lv90_p15"], 1),
            (ref_spd_f if type(ref_spd_f) is int else int(round(ref_spd_f))),
        )
    else:
        ref_gs, ref_es, ref_spd = gs, es, spd_i
    return (
        item,
        eff_lv,
        lv_corr,
        rank,
        enh,
        stage,
        gear,
        set_en,
        main_type,
        main_bit,
        mslot,
        locked,
        reforgeable,
        ref_now,
        gs,
        es,
        spd_f,
        spd_i,
        ref_gs,
        ref_es,
        ref_spd,
        vals,
        sub_mask,
        nf_mask,
        unk_nf,
        flat_cnt,
        nf_gs_raw,
        has_dup,
        spd_exp,
        eff_raw,
        eff_rolls,
        res_raw,
        res_rolls,
        ff_rolls,
        mod_slot,
        subs_info,
    )


def calc_gs(
    item: dict[str, Any], *, rules: dict[str, Any] | None = None, rules_path: str | os.PathLike[str] | None = None
) -> float:
    if rules is not None and "_compiled_bundle" not in rules:
        return _raw_calc_gs(item, rules["substat_gs_weights"], rules["flat_gs_divisors"])
    return _parse_item(item, _get_rules_bundle(rules, rules_path), "", False)[14]


def estimate_reforged_lv90(
    item: dict[str, Any], *, rules: dict[str, Any] | None = None, rules_path: str | os.PathLike[str] | None = None
) -> tuple[float, float, int]:
    p = _parse_item(item, _get_rules_bundle(rules, rules_path), "", False)
    return p[18], p[19], p[20]


def estimate_ingame_es(
    item: dict[str, Any],
    effective_level: int | None = None,
    *,
    use_reforged: bool = False,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> float:
    if rules is not None and "_compiled_bundle" not in rules and not use_reforged:
        gs = _raw_calc_gs(item, rules["substat_gs_weights"], rules["flat_gs_divisors"])
        lv = resolve_effective_level(item)[0] if effective_level is None else int(effective_level)
        enh = max(0, min(15, int(item.get("enhance") or 0)))
        es_anc = {int(k): tuple(float(v) for v in vs) for k, vs in rules["es_bonus_anchors"].items()}
        min_lv = min(es_anc)
        anc = next((es_anc[k] for k in sorted(es_anc, reverse=True) if lv >= k), None) or tuple(
            round(x * max(float(rules.get("es_below_70_min_scale", 0.45)), lv / float(min_lv)), 2)
            for x in es_anc[min_lv]
        )
        i, rem = divmod(enh, 3)
        return round(
            gs + (float(anc[min(i, 5)]) if (i >= 5 or rem == 0) else anc[i] + (anc[i + 1] - anc[i]) * (rem / 3.0)), 1
        )
    b = _get_rules_bundle(rules, rules_path)
    p = _parse_item(item, b, "", False)
    eff_lv = p[1] if effective_level is None else int(effective_level)
    if use_reforged and eff_lv == 85 and p[12]:
        if p[4] >= 15:
            return p[19]
        if isinstance(subs := item.get("substats"), list) and subs:
            sr: dict[str, float] = {}
            for s in subs:
                if st := str(s.get("type") or ""):
                    sr[st] = sr.get(st, 0.0) + float(
                        s.get("reforgedValue" if s.get("reforgedValue") is not None else "value") or 0
                    )
            gs_r = round(sum(_stat_gs(st, v, b) for st, v in sr.items()), 1)
        else:
            rd = item.get("reforgedStats") or item.get("augmentedStats") or {}
            gs_r = round(sum(_stat_gs(str(k), float(v), b) for k, v in rd.items() if isinstance(v, (int, float))), 1)
        return round(gs_r + b["es_lv90_p15"], 1)
    if effective_level is None:
        return p[15]
    me = b["es_main_cache"].get((eff_lv, p[4]))
    return round(p[14] + (me if me is not None else _main_es_slow(eff_lv, p[4], b)), 1)


def _remaining_rolls(rank: str, enh: int) -> tuple[int, int]:
    steps = max(0, (15 - enh + 2) // 3)
    return steps, max(
        0,
        steps
        - (
            1
            if (rank == "Heroic" and enh < 12)
            else (2 if (rank == "Rare" and enh < 9) else (1 if (rank == "Rare" and enh < 12) else 0))
        ),
    )


def has_plus0_synergy(
    item: dict[str, Any], *, rules: dict[str, Any] | None = None, rules_path: str | os.PathLike[str] | None = None
) -> bool:
    b = _get_rules_bundle(rules, rules_path)
    p = _parse_item(item, b, "", False)
    return p[10] < 8 and b["p0_lut"][(p[23] << 3) | p[10]]


def _is_eff_res_pure_support_plus0(
    enh: int, gear: str, main_bit: int, mslot: int, sub_mask: int, b: dict[str, Any]
) -> bool:
    if enh > 3 or (sub_mask & (BIT_EFF | BIT_RES)) != (BIT_EFF | BIT_RES):
        return False
    if gear == "Boots" and main_bit == BIT_SPD:
        return True
    qm = b["pure_support_mask"]
    return (sub_mask & qm) == qm and (mslot == 0 or (mslot < 8 and bool((qm | BIT_SPD) & (1 << (mslot - 1)))))


def _best_archetype_synergy_fast(p: tuple[Any, ...], b: dict[str, Any]) -> tuple[str, float, float]:
    gear, mt, gs, v = p[6], p[8], p[14], p[21]
    tgs, grace, is_left = (
        (gs if gs > 1.0 else 1.0),
        _is_eff_res_pure_support_plus0(p[4], gear, p[9], p[10], p[22], b),
        gear in _LEFT_SLOTS,
    )
    atk_p, hp_p, def_p, eff_p, res_p, cr, cd, spd, atk_f, hp_f, def_f = v
    cr16, cd114 = cr * 1.6, cd * 1.14
    us = (
        atk_p + cr16 + cd114 + spd * 2.0 + atk_f * _INV11,
        hp_p + def_p * 0.95 + cr16 + cd114 + spd * 1.8,
        atk_p + hp_p * 0.95 + def_p * 0.85 + cd114 + spd * 1.8,
        hp_p + def_p + res_p + spd * 2.0 + hp_f * _INV56 + def_f * _INV6 + (eff_p * 0.75 if grace else 0.0),
        spd * 2.2 + eff_p * 1.1 + hp_p * 0.85 + def_p * 0.8 + atk_p * 0.7 + (res_p * 0.75 if grace else 0.0),
    )
    bn, bs, br, bm = "通用", -1.0, 0.5, 1.0
    for i in range(5):
        u = us[i]
        mult = 1.0 if is_left else (1.0 if mt in _ARCH_MAINS[i].get(gear, ()) else 0.45)
        if (sc := u * mult) > bs:
            bs, bn, br, bm = sc, _ARCH_NAMES[i], (1.0 if u >= tgs else u / tgs), mult
    return bn, round(br, 3), bm


def _empty_mod(
    rt: str, total_gs: float, ref_es: float, suggestion: str = "", eff_gs: float | None = None
) -> dict[str, Any]:
    d = _EMPTY_MOD_BASE.copy()
    eg = total_gs if eff_gs is None else eff_gs
    d["range_tier"], d["pre_mod_effective_gs"], d["post_mod_effective_gs"] = rt, eg, eg
    d["pre_mod_total_gs"], d["post_mod_total_gs"], d["post_mod_reforged_es"], d["suggestion"] = (
        total_gs,
        total_gs,
        ref_es,
        suggestion,
    )
    return d


def _mod_ineligible_empty(
    raw: dict[str, Any], eff_lv: int, rank: str, enh: int, gs: float, ref_es: float
) -> dict[str, Any]:
    rt = "reforged" if eff_lv >= 90 else "unreforged"
    if not raw.get("substats"):
        return _empty_mod(rt, gs, ref_es)
    if rank != "Epic" and rank != "Heroic":
        return _empty_mod(rt, gs, ref_es, "低品质装备不建议使用属性变换石")
    if eff_lv <= 84:
        return _empty_mod(rt, gs, ref_es, f"Lv{eff_lv}<=84 旧装不建议使用属性变换石")
    if rank == "Heroic" and enh == 0:
        return _empty_mod(rt, gs, ref_es, "紫装 +0 尚未开启第 4 条副词条，暂不评估属性变换石")
    return _empty_mod(rt, gs, ref_es, f"当前强化 +{enh} 未达 +9，暂不评估变换石潜能")


def _best_cluster_mask(
    subs_info: list[tuple[int, str, int, int, float, float, int]],
    exclude_idx: int,
    act_nf: int,
    max_gs: float,
    has_dup: bool,
    mslot: int,
    main_bit: int,
    set_name: str,
    b: dict[str, Any],
    forb_mask: int,
    occ_mask: int | None,
    allow_spd: bool,
    prot_mask: int,
    act_all: int,
) -> int:
    lfill = (
        NON_FLAT_MASK & ~(forb_mask | main_bit | occ_mask | (0 if allow_spd else BIT_SPD))
        if occ_mask is not None
        else 0
    )
    sbonus, prot_luts = b["set_c_bonus"].get(set_name, _ZERO_11), _ensure_prot_luts(b)
    if not has_dup and max_gs < 88.0 and mslot < 8 and (pid := b["set_prot_pid"].get(set_name, 0)) >= 0:
        cand, uniq = prot_luts[pid][(act_nf << 3) | mslot]
        if not cand:
            return 0
        if uniq and (lfill == 0 or (uniq & lfill)):
            return uniq
        best_cm, best_sc = 0, -1.0
        for ci, cm, bval in cand:
            base = bval + sbonus[ci] + (50.0 if (lfill and (cm & lfill)) else 0.0)
            if base + max_gs <= best_sc:
                continue
            m = act_nf & cm
            sc = base + (
                max_gs
                if m == act_nf
                else (0.0 if m == 0 else sum(r[5] for r in subs_info if r[0] != exclude_idx and (r[3] & m)))
            )
            if sc > best_sc:
                best_sc, best_cm = sc, cm
        return best_cm
    if not (cms := b["clusters_by_main"][mslot]):
        return 0
    p_prot, best_cm, best_sc = act_all & prot_mask, 0, -1.0
    for ci, cm in cms:
        m = act_nf & cm
        cnt = sum(1 for r in subs_info if r[0] != exclude_idx and (r[3] & m)) if has_dup else m.bit_count()
        base = (
            cnt * 100.0
            + sbonus[ci]
            + (50.0 if (lfill and (cm & lfill)) else 0.0)
            + ((p_prot & cm).bit_count() * 120.0 if p_prot else 0.0)
        )
        if base + max_gs <= best_sc:
            continue
        sc = base + (
            max_gs
            if m == act_nf
            else (0.0 if m == 0 else sum(r[5] for r in subs_info if r[0] != exclude_idx and (r[3] & m)))
        )
        if sc > best_sc:
            best_sc, best_cm = sc, cm
    return best_cm


def _recommend_mod_gem_fast(
    p: tuple[Any, ...],
    b: dict[str, Any],
    allow_speed_target: bool | None = None,
    gem_inventory: dict[Any, int] | None = None,
    min_reserve: int | dict[str, int] | None = None,
) -> dict[str, Any]:
    (
        raw,
        eff_lv,
        _,
        rank,
        enh,
        _,
        gear,
        set_en,
        _,
        main_bit,
        mslot,
        _,
        _,
        ref_now,
        gs,
        es,
        _,
        spd_i,
        _,
        ref_es,
        _,
        _,
        sub_mask,
        nf_mask,
        unk_nf,
        flat_cnt,
        nf_gs_raw,
        has_dup,
        _,
        _,
        _,
        _,
        _,
        _,
        mod_slot,
        subs_info,
    ) = p
    use_ref, rt = eff_lv >= 90, ("reforged" if eff_lv >= 90 else "unreforged")
    if (
        not raw.get("substats")
        or (rank != "Epic" and rank != "Heroic")
        or eff_lv <= 84
        or (rank == "Heroic" and enh == 0)
        or enh < 9
        or not subs_info
    ):
        return _mod_ineligible_empty(raw, eff_lv, rank, enh, gs, ref_es)
    locked_mod = mod_slot is not None
    all_nf_in_c = (not locked_mod) and unk_nf == 0 and mslot < 8 and b["all_in_lut"][(nf_mask << 3) | mslot]
    if all_nf_in_c and flat_cnt == 0:
        return _empty_mod(rt, gs, ref_es, "副词条已同向协同或均为核心/速度词条，无需使用属性变换石", gs)

    def_allow_spd, min_eff_gain, min_net_delta, min_remod_delta, min_remod_spd, min_gs_r2, min_spd_r2, _, _ = b[
        "mg_params"
    ]
    allow_spd, tiers_cfg = (
        (def_allow_spd if allow_speed_target is None else bool(allow_speed_target)),
        b["mod_gem"]["roll_efficiency_tiers"],
    )
    wip_ok = (
        True
        if enh >= 15
        else (
            es
            >= (
                b["heroic_yellow"] if rank == "Heroic" else (b["epic88_yellow"] if eff_lv >= 88 else b["epic85_yellow"])
            )[(enh // 3) * 3]
        )
    )
    forb_mask, prot_mask = (
        b["mod_gem_forbidden_mask"].get(gear or "Weapon", 0),
        b["mod_gem_set_protected_mask"].get(set_en, 0),
    )

    if locked_mod:
        cand_indices = [mod_slot]
    elif all_nf_in_c:
        cand_indices = [r[0] for r in subs_info if (r[3] & FLAT_MASK) and not (r[3] & prot_mask)]
    else:
        full_cm = _best_cluster_mask(
            subs_info,
            -1,
            nf_mask,
            nf_gs_raw,
            has_dup,
            mslot,
            main_bit,
            set_en,
            b,
            0,
            None,
            allow_spd,
            prot_mask,
            sub_mask,
        )
        cand_indices = [
            r[0]
            for r in subs_info
            if r[3] != BIT_SPD and not (r[3] & prot_mask) and ((r[3] & FLAT_MASK) or (full_cm and not (r[3] & full_cm)))
        ]
    if not cand_indices:
        return _empty_mod(
            rt, gs, ref_es, "副词条已同向协同或均为核心/速度词条，无需使用属性变换石", round(nf_gs_raw, 1)
        )

    pre_tbl, ref_pre, ref_g, w_t, d_t = (
        (b["mg_ref_pre"] if use_ref else b["mg_unref_pre"]),
        b["mg_ref_pre"],
        b["reforge_gains_tuple"],
        b["w_tuple"],
        b["d_tuple"],
    )
    mr_def, mr_core, best_key, best_data, any_res_blk = b["mr_default"], b["mr_core"], None, None, False

    for idx in cand_indices:
        _, src_type, src_sidx, src_bit, src_val, src_raw_gs, src_rolls = subs_info[idx]
        if src_rolls == 1:
            t_info, roll_ok, warning = (
                tiers_cfg["1"],
                (True if enh >= 15 else wip_ok),
                ("" if (enh >= 15 or wip_ok) else f"+{enh} 半成品未达黄/绿线，暂不建议评估变换石"),
            )
        elif src_rolls == 2:
            t_info, roll_ok, sz = (
                tiers_cfg["2"],
                ((enh >= 15) and (gs >= min_gs_r2 or spd_i >= min_spd_r2)),
                STAT_ZH.get(src_type, src_type),
            )
            warning = (
                f"「{sz}」已跳 2 次（rolls==2 仅限 +15 高分/高速主力装评估）"
                if enh < 15
                else ("" if roll_ok else f"「{sz}」已跳 2 次（轻折损），当前分数/速度未达主力门槛，暂不建议洗")
            )
        else:
            t_info, roll_ok, warning = (
                tiers_cfg["3"],
                False,
                f"警告：「{STAT_ZH.get(src_type, src_type)}」已跳 {src_rolls} 次（rolls>=3），属性变换折损极大，不建议洗",
            )
        if best_key is not None and ((best_key[0] == 1 and not roll_ok) or (best_key[1] == 1 and src_rolls != 1)):
            continue

        other_mask = 0
        if has_dup:
            for r in subs_info:
                if r[0] != idx:
                    other_mask |= r[3]
        else:
            other_mask = sub_mask ^ src_bit
        other_nf = other_mask & NON_FLAT_MASK
        avail = NON_FLAT_MASK & ~(
            forb_mask | main_bit | other_mask | (0 if allow_spd else BIT_SPD) | (0 if locked_mod else src_bit)
        )
        if locked_mod and (src_bit == BIT_SPD or (src_bit & prot_mask)):
            avail &= src_bit
        if not avail:
            continue

        clamped = 6 if src_rolls > 6 else (1 if src_rolls < 1 else src_rolls)
        act_nf_gs = nf_gs_raw - (src_raw_gs if (src_bit & NON_FLAT_MASK) else 0.0)
        tgt_cm = _best_cluster_mask(
            subs_info,
            idx,
            other_nf,
            act_nf_gs,
            has_dup,
            mslot,
            main_bit,
            set_en,
            b,
            forb_mask,
            other_mask,
            allow_spd,
            prot_mask,
            other_mask,
        )
        m_other = other_nf & tgt_cm
        other_cnt, other_eff_gs = 0, 0.0
        for r in subs_info:
            if r[0] != idx and (r[3] & m_other):
                other_cnt += 1
                other_eff_gs += r[5]
        src_in_c = bool((src_bit & tgt_cm) and not (src_bit & FLAT_MASK))
        pre_eff_gs = round(other_eff_gs + (src_raw_gs if src_in_c else 0.0), 1)
        ref_src_gs = (
            (
                (src_val + ref_g[src_sidx][clamped]) * w_t[src_sidx]
                if src_sidx < 8
                else ((src_val + ref_g[src_sidx][clamped]) / d_t[src_sidx - 8] if d_t[src_sidx - 8] > 0 else 0.0)
            )
            if (ref_now and src_sidx >= 0)
            else 0.0
        )

        in_c = avail & tgt_cm
        c_ord = b["cm_order"].get(tgt_cm)
        t_list = (tuple(ti for ti in c_ord if in_c & (1 << ti)) if c_ord else _AVAIL_ORDER[in_c]) + _AVAIL_ORDER[
            avail & ~tgt_cm
        ]
        other_eff_r = round(other_eff_gs, 1)
        for ti in t_list:
            tbit = 1 << ti
            tgt_in_c = bool(tbit & tgt_cm)
            if not tgt_in_c and best_key is not None and best_key[2]:
                break
            if (entry := pre_tbl[ti][clamped]) is None:
                continue
            lo, hi, exp_val, tgt_raw_gs = entry
            if locked_mod and tbit == src_bit and exp_val <= src_val:
                continue
            if gem_inventory is not None:
                tgt_st = STAT_LIST[ti]
                inv_avail = next(
                    (
                        int(gem_inventory[k])
                        for k in ((set_en, tgt_st), f"{set_en}:{tgt_st}", tgt_st)
                        if k in gem_inventory
                    ),
                    0,
                )
                floor = (
                    max(0, min_reserve)
                    if isinstance(min_reserve, int)
                    else (
                        max(0, int(min_reserve.get(tgt_st, min_reserve.get("default", mr_def))))
                        if isinstance(min_reserve, dict)
                        else mr_core.get(tgt_st, mr_def)
                    )
                )
                if inv_avail <= floor:
                    any_res_blk = True
                    continue
            post_eff_gs = round(other_eff_gs + tgt_raw_gs, 1) if tgt_in_c else other_eff_r
            eff_gain, net_delta = round(post_eff_gs - pre_eff_gs, 1), round(tgt_raw_gs - src_raw_gs, 1)
            gain_ok, remod_kind = (eff_gain >= min_eff_gain and net_delta >= min_net_delta), 0
            if locked_mod:
                if src_bit == BIT_SPD and tbit == BIT_SPD and (exp_val - src_val) < min_remod_spd:
                    gain_ok, remod_kind = False, 1
                elif net_delta < min_remod_delta:
                    gain_ok, remod_kind = False, 2
            rec = roll_ok and tgt_in_c and gain_ok
            hpot = (
                rec
                and src_rolls == 1
                and other_cnt >= 3
                and ((src_bit & FLAT_MASK) != 0 or not src_in_c)
                and (enh >= 15 or (9 <= enh < 15 and wip_ok))
            )
            rk = (1 if rec else 0, 1 if hpot else 0, 1 if tgt_in_c else 0, -src_rolls, eff_gain, net_delta, post_eff_gs)
            if best_key is None or rk > best_key:
                best_key, best_data = (
                    rk,
                    (
                        idx,
                        src_type,
                        src_val,
                        src_rolls,
                        clamped,
                        src_raw_gs,
                        ref_src_gs,
                        ti,
                        lo,
                        hi,
                        exp_val,
                        tgt_raw_gs,
                        t_info["tier"],
                        t_info["label"],
                        pre_eff_gs,
                        post_eff_gs,
                        eff_gain,
                        net_delta,
                        warning,
                        remod_kind,
                        rec,
                        hpot,
                    ),
                )

    if best_data is not None:
        (
            idx,
            src_type,
            src_val,
            src_rolls,
            clamped,
            src_raw_gs,
            ref_src_gs,
            ti,
            lo,
            hi,
            exp_val,
            tgt_raw_gs,
            tier,
            t_lbl,
            pre_eff_gs,
            post_eff_gs,
            eff_gain,
            net_delta,
            warning,
            rk_kind,
            rec,
            hpot,
        ) = best_data
        tgt_stat = STAT_LIST[ti]
        post_ref_es = (
            round(ref_es - ref_src_gs + ref_pre[ti][clamped][3], 1)
            if ref_now
            else round(ref_es - src_raw_gs + tgt_raw_gs, 1)
        )  # type: ignore[index]
        sz, tz, unit, lnote = (
            STAT_ZH.get(src_type, src_type),
            STAT_ZH.get(tgt_stat, tgt_stat),
            ("%" if ti != 7 else ""),
            ("（已转换槽位锁定，仅可重洗此条）" if locked_mod else ""),
        )
        if rec:
            prefix = "建议+15后用上级变换石" if enh < 15 else "建议用上级变换石"
            tier_desc = "Lv90重铸档" if use_ref else "未重铸/Lv88档"
            sugg = (
                f"{prefix}将「{sz}({src_rolls}跳)」换为「{tz}」"
                f"（{tier_desc}上级石 {lo}-{hi}{unit}，均值{exp_val}{unit}，"
                f"有效GS {pre_eff_gs}->{post_eff_gs} +{eff_gain}，总GS {net_delta:+.1f}）{lnote}"
            )
        elif warning:
            sugg = f"{warning}{lnote}"
        elif rk_kind == 1:
            sugg = (
                f"不建议重洗「{sz}({src_rolls}跳)」：速度预期提升仅 +{exp_val - src_val:.1f} "
                f"(<{min_remod_spd})，不建议重洗{lnote}"
            )
        elif rk_kind == 2:
            sugg = (
                f"不建议重洗「{sz}({src_rolls}跳)」：已改装槽位重洗总GS净增仅 {net_delta:+.1f} "
                f"(<+{min_remod_delta:.1f})，不建议重洗{lnote}"
            )
        else:
            sugg = (
                f"不建议洗「{sz}({src_rolls}跳)」：换为「{tz}」净收益不足"
                f"（有效GS {eff_gain:+.1f}，总GS {net_delta:+.1f}）{lnote}"
            )
        return {
            "eligible": True,
            "recommended": rec,
            "high_mod_potential": hpot,
            "range_tier": rt,
            "locked_to_modified_slot": locked_mod,
            "modified_slot_index": mod_slot,
            "source_index": idx,
            "source_stat": src_type,
            "source_stat_zh": sz,
            "source_value": src_val,
            "source_rolls": src_rolls,
            "target_stat": tgt_stat,
            "target_stat_zh": tz,
            "expected_range": [lo, hi],
            "expected_value": exp_val,
            "tier": tier,
            "tier_label": t_lbl,
            "pre_mod_effective_gs": pre_eff_gs,
            "post_mod_effective_gs": post_eff_gs,
            "effective_gs_gain": eff_gain,
            "pre_mod_total_gs": gs,
            "post_mod_total_gs": round(gs + net_delta, 1),
            "net_total_gs_delta": net_delta,
            "post_mod_reforged_es": post_ref_es,
            "warning": warning,
            "suggestion": sugg,
            "fribbels_hint": _FRIBBELS_MOD_HINT,
        }

    res = _empty_mod(rt, gs, ref_es)
    if locked_mod and mod_slot is not None:
        _, src_type, _, _, src_val, _, src_rolls = subs_info[mod_slot]
        sz, tk = STAT_ZH.get(src_type, src_type), ("1" if src_rolls == 1 else ("2" if src_rolls == 2 else "3"))
        res.update(
            {
                "eligible": True,
                "locked_to_modified_slot": True,
                "modified_slot_index": mod_slot,
                "source_index": mod_slot,
                "source_stat": src_type,
                "source_stat_zh": sz,
                "source_value": src_val,
                "source_rolls": src_rolls,
                "tier": tiers_cfg[tk]["tier"],
                "tier_label": tiers_cfg[tk]["label"],
                "suggestion": f"已转换槽位为「{sz}({src_rolls}跳)」，保持现状不建议重洗或改换其他属性（已转换槽位锁定）",
            }
        )
    elif any_res_blk:
        res["reserve_blocked"], res["suggestion"] = (
            True,
            "目标变换石库存已触及预留底线（min_reserve），已自动保护不消耗",
        )
    return res


def recommend_mod_gem(
    item: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
    allow_speed_target: bool | None = None,
    gem_inventory: dict[Any, int] | None = None,
    min_reserve: int | dict[str, int] | None = None,
) -> dict[str, Any]:
    b = _get_rules_bundle(rules, rules_path)
    return _recommend_mod_gem_fast(
        _parse_item(item, b, "Weapon", True), b, allow_speed_target, gem_inventory, min_reserve
    )


def recommend_mod_candidates(
    items: list[dict[str, Any]],
    *,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
    min_enhance: int = 15,
    profile: dict[str, Any] | None = None,
    gem_inventory: dict[Any, int] | None = None,
    min_reserve: int | dict[str, int] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    b = _get_rules_bundle(rules, rules_path)
    min_gs, min_spd = b["mg_params"][7], b["mg_params"][8]
    prof = (
        profile
        if profile is not None
        else (
            build_account_profile(items, rules={"_compiled_bundle": b})
            if len(items) >= MIN_ITEMS_FOR_AUTO_CALIBRATION
            else _default_profile(b, "mid_late")
        )
    )
    results = []
    for it in items:
        p = _parse_item(it, b, "Weapon", True)
        if (
            p[1] < 85
            or p[4] < min_enhance
            or p[3] not in ("Epic", "Heroic")
            or (min_enhance >= 15 and p[14] < min_gs and p[17] < min_spd)
        ):
            continue
        ev = _evaluate_piece_parsed(p, b, prof, None, None)
        if not ev["verdict"].startswith("❌") and ev["mod_potential"]["recommended"]:
            results.append((it, ev["mod_potential"]))
    results.sort(
        key=lambda x: (
            1 if x[1]["high_mod_potential"] else 0,
            -x[1]["source_rolls"],
            x[1]["effective_gs_gain"],
            x[1]["net_total_gs_delta"],
            x[1]["post_mod_effective_gs"],
        ),
        reverse=True,
    )
    if gem_inventory is None:
        return results
    rem, out = dict(gem_inventory), []
    for it, _ in results:
        if (mp := recommend_mod_gem(it, rules={"_compiled_bundle": b}, gem_inventory=rem, min_reserve=min_reserve))[
            "recommended"
        ]:
            tgt, sn = mp["target_stat"], it.get("set", "")
            for k in ((sn, tgt), f"{sn}:{tgt}", tgt):
                if k in rem:
                    rem[k] = int(rem[k]) - 1
                    break
            out.append((it, mp))
    return out


def _build_profile_core(
    total: int,
    sc: Counter[str],
    ssc: Counter[tuple[str, str]],
    lv85_gs: list[float],
    lv90_cnt: int,
    spds: dict[str, list[int]],
    unk: set[str],
    catalog: GameCatalog | None,
    b: dict[str, Any],
    force_cal: bool,
    stage_ov: str | None,
) -> dict[str, Any]:
    ac, known = b["account_stages"], b["known_sets"]
    cls_c, stg_c, cal_c = ac["classification"], ac["stages"], ac["slot_top5_calibration"]
    cal = bool(force_cal or total >= MIN_ITEMS_FOR_AUTO_CALIBRATION)
    med = round(float(statistics.median(lv85_gs)), 1) if lv85_gs else 0.0
    ec, end_c = cls_c["early"], cls_c["endgame"]
    if stage_ov and stage_ov in stg_c:
        stage = stage_ov
    elif not cal:
        stage = "mid_late"
    elif (lv90_cnt >= int(end_c["high_lv90_ge"]) and med >= float(end_c["high_median_gs_ge"])) or (
        lv90_cnt >= int(end_c["very_high_lv90_ge"]) and med >= float(end_c["very_high_median_gs_ge"])
    ):
        stage = "endgame"
    elif (
        lv90_cnt < int(ec["lv90_lt"])
        or len(lv85_gs) < int(ec["lv85_plus_p15_lt"])
        or (med < float(ec["low_median_gs_lt"]) and lv90_cnt < int(ec["low_median_lv90_lt"]))
    ):
        stage = "early"
    else:
        stage = "mid_late"

    preset, bins, amax = stg_c[stage], cal_c["bins"], int(cal_c["above_max_protect_spd"])
    slot_lines: dict[str, dict[str, Any]] = {}
    for sl in NON_BOOTS_SLOTS:
        t5 = sorted(spds[sl], reverse=True)[:5]
        fifth = t5[4] if len(t5) >= 5 else (t5[-1] if t5 else 0)
        prot = (
            int(preset["default_slot_spd_protect"][sl])
            if (not cal or not t5)
            else (
                int(bins[0]["protect_spd"])
                if stage == "early"
                else next((int(e["protect_spd"]) for e in bins if fifth <= int(e["max_fifth"])), amax)
            )
        )
        slot_lines[sl] = {
            "gear_zh": catalog.gear_zh(sl) if catalog else GEAR_ZH.get(sl, sl),
            "top5": t5,
            "top1": t5[0] if t5 else 0,
            "top5_5th": fifth,
            "top5_avg": round(sum(t5) / len(t5), 1) if t5 else 0.0,
            "is_bottleneck": (sl in _WH_SLOTS) if (not cal or not t5) else (fifth <= int(bins[0]["max_fifth"])),
            "spd_protect_line": prot,
        }
    bt5 = sorted(spds["Boots"], reverse=True)[:5]
    slot_lines["Boots"] = {
        "gear_zh": catalog.gear_zh("Boots") if catalog else GEAR_ZH["Boots"],
        "top5": bt5,
        "top1": bt5[0] if bt5 else 0,
        "top5_5th": bt5[4] if len(bt5) >= 5 else (bt5[-1] if bt5 else 0),
        "top5_avg": round(sum(bt5) / len(bt5), 1) if bt5 else 0.0,
        "is_bottleneck": False,
        "spd_protect_line": int(
            cal_c["boots_early_protect_spd"] if stage == "early" else cal_c["boots_default_protect_spd"]
        ),
    }
    scarce, abundant = (
        (sorted(s for s, c in sc.items() if c < b["scarce_set_total_cut"]) if cal else []),
        (sorted(s for s, c in sc.items() if c >= b["abundant_set_total_cut"]) if cal else []),
    )
    for us in sorted(unk):
        if us not in scarce:
            scarce.append(us)
    sc_d, ssc_d, tmap = dict(sc), dict(ssc), {}
    if cal:
        s_cut, sl_cut, a_cut = b["scarce_set_total_cut"], b["scarce_slot_set_cut"], b["abundant_set_total_cut"]
        for sn, tot in sc_d.items():
            for g in ALL_SLOTS:
                tmap[(sn, g)] = (
                    "unknown"
                    if sn not in known
                    else (
                        "scarce"
                        if (tot < s_cut or ssc_d.get((sn, g), 0) <= sl_cut)
                        else ("abundant" if tot >= a_cut else "normal")
                    )
                )

    def fmt(ns: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "set": s,
                "set_zh": catalog.set_zh(s)
                if (catalog and s in known)
                else (f"未知新套装({s})" if s not in known else b["set_zh"].get(s, s)),
                "count": sc.get(s, 0),
            }
            for s in ns
        ]

    cull_es, tol = float(preset["reforge_cull_es"]), b["scarce_yellow_tolerance"]
    sfx = {"early": "Early", "mid_late": "Mid-Late", "endgame": "Endgame"}
    return {
        "stage": stage,
        "stage_zh": f"{preset['label_zh']}({sfx[stage]})" if stage in sfx else preset["label_zh"],
        "calibrated": cal,
        "total_items": total,
        "lv85_plus15_count": len(lv85_gs),
        "median_gs_85_15": med,
        "lv90_count": lv90_cnt,
        "reforge_min_es": cull_es,
        "plus0_strictness_delta": float(preset["plus0_strictness_delta"]),
        "yellow_strictness": {"early": "lenient", "mid_late": "standard", "endgame": "strict"}.get(stage, "standard"),
        "scarce_sets": scarce,
        "scarce_sets_detail": fmt(scarce),
        "abundant_sets": abundant,
        "abundant_sets_detail": fmt(abundant),
        "unknown_sets": sorted(unk),
        "slot_speed_lines": slot_lines,
        "_set_counts": sc_d,
        "_slot_set_counts": ssc_d,
        "_slot_spd_cuts": {sl: slot_lines[sl]["spd_protect_line"] for sl in ALL_SLOTS},
        "_tier_map": tmap,
        "_tier_sig": (cal, id(sc_d), id(ssc_d)),
        "_cull_p5": round(cull_es + 5.0, 1),
        "_cull_mtol": round(cull_es - tol, 1),
    }


def build_account_profile(
    items: list[dict[str, Any]],
    catalog: GameCatalog | None = None,
    *,
    force_calibrate: bool = False,
    stage_override: str | None = None,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    b = _get_rules_bundle(rules, rules_path)
    known, sinfo_get = b["known_sets"], b["stat_info"].get
    sc: Counter[str] = Counter()
    ssc: Counter[tuple[str, str]] = Counter()
    lv85_gs: list[float] = []
    lv90_cnt = 0
    spds: dict[str, list[int]] = {sl: [] for sl in ALL_SLOTS}
    unk: set[str] = set()
    for it in items:
        raw_lv = it.get("level") or 0
        eff_lv = resolve_effective_level(it)[0] if raw_lv == 56 else int(raw_lv)
        enh, set_en, gear = int(it.get("enhance") or 0), it.get("set") or "", it.get("gear") or ""
        if set_en:
            sc[set_en] += 1
            if set_en not in known:
                unk.add(set_en)
            if gear:
                ssc[(set_en, gear)] += 1
        if eff_lv >= 90:
            lv90_cnt += 1
        need_gs, need_spd = (eff_lv >= 85 and enh >= 15), gear in spds
        if need_gs or need_spd:
            gs_r = spd_f = 0.0
            if type(subs := it.get("substats")) is list and subs:
                for s in subs:
                    if not (st := s.get("type")):
                        continue
                    v = s.get("value") or 0
                    if (info := sinfo_get(st)) is not None:
                        if info[0] == 7:
                            spd_f += v
                        if need_gs:
                            gs_r += (v / info[2] if info[2] > 0 else 0.0) if info[3] else (v * info[2])
                    elif need_gs:
                        gs_r += _stat_gs(str(st), float(v), b)
            elif type(aug := it.get("augmentedStats")) is dict:
                spd_f = float(aug.get("Speed") or 0)
                if need_gs:
                    gs_r = sum(
                        _stat_gs(str(st), float(rv), b) for st, rv in aug.items() if isinstance(rv, (int, float))
                    )
            if need_gs:
                lv85_gs.append(round(gs_r, 1))
            if need_spd:
                spds[gear].append(spd_f if type(spd_f) is int else int(round(spd_f)))
    return _build_profile_core(
        len(items), sc, ssc, lv85_gs, lv90_cnt, spds, unk, catalog, b, force_calibrate, stage_override
    )


def _classify_set_tier(
    set_en: str,
    gear: str,
    prof: dict[str, Any],
    b: dict[str, Any],
    *,
    set_counts: dict[str, Any] | None = None,
    slot_set_counts: dict[tuple[str, str], int] | None = None,
    fallback_default_scarce: bool = False,
) -> str:
    if (
        set_counts is None
        and slot_set_counts is None
        and (tmap := prof.get("_tier_map"))
        and prof.get("_tier_sig")
        == (prof.get("calibrated"), id(prof.get("_set_counts")), id(prof.get("_slot_set_counts")))
    ):
        if (hit := tmap.get((set_en, gear))) is not None:
            return hit
    if set_en and set_en not in b["known_sets"]:
        return "unknown"
    eff_sc = set_counts if set_counts is not None else (prof.get("_set_counts") if prof.get("calibrated") else None)
    eff_ssc = (
        slot_set_counts
        if slot_set_counts is not None
        else (prof.get("_slot_set_counts") if prof.get("calibrated") else None)
    )
    if eff_sc is not None or eff_ssc is not None:
        tot = None
        if eff_sc is not None:
            v = eff_sc.get(set_en, 0)
            tot = (
                v
                if type(v) is int
                else (
                    int(v.get("total", 0))
                    if isinstance(v, dict)
                    else (int(v[0]) if isinstance(v, (tuple, list)) and v else int(v or 0))
                )
            )
        sc = eff_ssc.get((set_en, gear), 0) if eff_ssc is not None else None
        if (tot is not None and tot < b["scarce_set_total_cut"]) or (sc is not None and sc <= b["scarce_slot_set_cut"]):
            return "scarce"
        return "abundant" if (tot is not None and tot >= b["abundant_set_total_cut"]) else "normal"
    return "scarce" if (fallback_default_scarce and set_en in b["default_scarce_sets"]) else "normal"


def _inspect_herodata_stale(catalog: GameCatalog, b: dict[str, Any]) -> dict[str, Any]:
    sd, hp = int(b["herodata_stale_days"]), catalog.data_dir / "cache" / "herodata.json"
    if not hp.is_file():
        return {
            "herodata_stale": True,
            "warnings": [f"未找到本地英雄数据文件 {hp}，建议运行 python scripts/sync_upstream.py sync 同步上游数据。"],
        }
    age = max(
        0,
        int(
            (
                dt.datetime.now(dt.timezone.utc) - dt.datetime.fromtimestamp(hp.stat().st_mtime, tz=dt.timezone.utc)
            ).total_seconds()
            // 86400
        ),
    )
    return (
        {
            "herodata_stale": True,
            "warnings": [
                f"本地 herodata.json 距今已 {age} 天未更新（超过 {sd} 天阈值），"
                "建议运行 python scripts/sync_upstream.py check 检查同步上游数据。"
            ],
        }
        if age > sd
        else {"herodata_stale": False, "warnings": []}
    )


def _track_a_thresholds(
    p: tuple[Any, ...], stage: int, flat_cnt: int, set_tier: str, delta0: float, b: dict[str, Any]
) -> tuple[float, float, str]:
    eff_lv, rank, gear, set_en, main_bit, mslot, nf_mask = p[1], p[3], p[6], p[7], p[9], p[10], p[23]
    st = 15 if stage >= 15 else min(stage, 12)
    if rank == "Heroic":
        g, y = b["heroic_green"][st], b["heroic_yellow"][st]
        return (round(g + delta0, 1), round(y + delta0, 1), f"Lv{eff_lv}紫装") if st == 0 else (g, y, f"Lv{eff_lv}紫装")
    if eff_lv >= 88:
        g, y = b["epic88_green"][st], b["epic88_yellow"][st]
        return (round(g + delta0, 1), round(y + delta0, 1), f"Lv{eff_lv}红装") if st == 0 else (g, y, f"Lv{eff_lv}红装")
    if st == 0:
        p0 = b["epic85_p0"]
        if flat_cnt == 1:
            c0 = round(p0["single_flat"] + delta0, 1)
            return c0, c0, "Lv85红装(单固定值)"
        rel, syn = b["relaxed_plus0_sets"], (mslot < 8 and b["p0_lut"][(nf_mask << 3) | mslot])
        if (
            ((set_en in rel and set_tier != "abundant") or set_tier in ("scarce", "unknown")) and (set_en in rel or syn)
        ) or (gear == "Boots" and main_bit == BIT_SPD):
            c0 = round(p0["relaxed_or_speed_boots"] + delta0, 1)
            return c0, c0, "Lv85红装(稀缺/高价值套/速度鞋放宽)"
        c0 = round((p0["synergy"] if syn else p0["no_synergy"]) + delta0, 1)
        return c0, c0, ("Lv85红装" if syn else "Lv85红装(无协同普通套)")
    return b["epic85_green"][st], b["epic85_yellow"][st], "Lv85红装"


def _eval_speed_track(
    p: tuple[Any, ...], has_hard_conflict: bool, gear_lbl: str, delta0: float, b: dict[str, Any]
) -> dict[str, Any] | None:
    eff_lv, rank, enh, stage, gear, set_en, main_bit, reforgeable, es, cur_spd, flat_cnt, spd_exp = (
        p[1],
        p[3],
        p[4],
        p[5],
        p[6],
        p[7],
        p[9],
        p[12],
        p[15],
        p[17],
        p[25],
        p[28],
    )
    if cur_spd <= 0 or gear in b["track_b_exclude_slots"] or (rank != "Epic" and rank != "Heroic"):
        return None
    is_epic, is_wh, is_spd_set, is_flat_r = (
        (rank == "Epic"),
        gear in _WH_SLOTS,
        set_en == "SpeedSet",
        (gear in _FLAT_RIGHT_SLOTS and bool(main_bit & FLAT_MASK)),
    )
    steps_l, exist_l = _remaining_rolls(rank, enh)
    chances = steps_l if is_epic else exist_l
    max_pos = cur_spd + chances * (5 if eff_lv >= 88 else 4)
    max_ref = max_pos + (4 if (reforgeable and max_pos >= 16) else (3 if reforgeable else 0))
    fr, p0, mid = b["track_b_flat_right"], b["track_b_plus0"], b["track_b_mid"]
    passed = is_s = force_max = False
    rule = vtext = ""

    if is_flat_r:
        if stage == 0:
            req = int(fr["plus0_min_spd"])
            passed, rule, vtext = (
                cur_spd >= req,
                f"右三件固定主属赌速(+0仅{req}速起)",
                f"🔥赌速达标(右三固值{req}速起赌，当前{cur_spd}速 >= +0红线{req}速)",
            )
        elif stage == 3:
            req, mr = int(fr["plus3_min_spd"]), int(fr["plus3_min_rolls"])
            passed, is_s, rule, vtext = (
                ((spd_exp >= mr and cur_spd >= req) if spd_exp is not None else (cur_spd >= req)),
                cur_spd >= 8,
                f"右三件固定主属赌速(+3必须跳速≥{req})",
                f"🔥赌速达标(右三固值+3已跳速，当前{cur_spd}速)",
            )
        elif stage == 6:
            cut = int(fr["plus6_speed_set_min_spd"] if is_spd_set else fr["plus6_other_set_min_spd"])
            passed, is_s, rule, vtext = (
                cur_spd >= cut,
                cur_spd >= 11,
                f"右三件固定主属赌速(+6≥{cut}速)",
                f"🔥赌速达标(右三固值当前{cur_spd}速 >= +6红线{cut}速)",
            )
        else:
            cut = int(
                fr["plus9_hard_protect_min_spd"]
                if stage == 9
                else (fr["plus12_hard_protect_min_spd"] if stage == 12 else fr["plus15_hard_protect_min_spd"])
            )
            passed = is_s = force_max = cur_spd >= cut
            rule, vtext = (
                f"右三件固定主属赌速(+{stage}≥{cut}速绝不止损直接拉满重铸)",
                f"🔥赌速达标(右三固值+{stage}达{cur_spd}速 >= {cut}速绝不止损线)",
            )
    elif has_hard_conflict and stage == 0 and cur_spd < 4:
        rule = "套装主属强冲突(+0仅≥4速可转赌速)"
    elif stage == 0:
        if eff_lv <= 84:
            req = int(p0["lv84_or_lower_min_spd"])
            passed = is_s = cur_spd >= req
            rule, vtext = (
                f"≤Lv84赌速特例(Lv{eff_lv}, +0要求≥{req}速)",
                f"🔥赌速达标(Lv{eff_lv}<=84 {req}速起赌，当前{cur_spd}速 >= +0红线{req}速)",
            )
        elif is_wh:
            req = int(
                p0["epic_wh_dual_flat_min_spd"]
                if (is_epic and flat_cnt >= 2)
                else (p0["epic_wh_min_spd"] if is_epic else p0["heroic_wh_min_spd"])
            )
            passed, is_s = cur_spd >= req, cur_spd >= 4
            if is_epic:
                extra = f"（含双固值要求>={req}速）" if flat_cnt >= 2 else ""
                rule, vtext = (
                    f"红装武/头全套赌速(+0≥{req}速{extra})",
                    f"🔥赌速达标(武/头当前{cur_spd}速 >= +0红线{req}速{extra})",
                )
            else:
                rule, vtext = (
                    f"紫装武/头放开{req}速起赌(+0≥{req}速，试+3)",
                    f"🔥赌速达标(紫装武/头当前{cur_spd}速 >= +0红线{req}速，试+3)",
                )
        elif is_epic:
            req = int(p0["epic_other_min_spd"])
            if cur_spd >= req:
                passed = is_s = True
                rule, vtext = f"{gear_lbl}赌速(+0≥{req}速)", f"🔥赌速达标(当前{cur_spd}速 >= +0红线{req}速)"
            else:
                obs = p0["epic_other_3spd_high_es"]
                cut3, mf = round(float(obs["base_es_cut"]) + delta0, 1), int(obs["max_flat_subs"])
                if cur_spd >= int(obs["min_spd"]) and flat_cnt <= mf and es >= cut3:
                    passed, rule, vtext = (
                        True,
                        f"{gear_lbl}统一3速高分观察(≤{mf}固值且估ES={es}≥{cut3})",
                        f"🔥赌速达标(3速高分观察：<={mf}固值且估ES={es} >= {cut3})",
                    )
                else:
                    rule = f"{gear_lbl}赌速(+0需≥{req}速，或红装3速且≤1固值且估ES≥{cut3})"
        else:
            req = int(p0["heroic_other_min_spd"])
            passed = is_s = cur_spd >= req
            rule, vtext = f"紫装{gear_lbl}赌速(+0≥{req}速)", f"🔥赌速达标(紫装当前{cur_spd}速 >= +0红线{req}速)"
    else:
        cuts, s_cuts, pfx = (
            (
                (mid["epic_speed_set"], (8, 11, 13, 15, 17), "速度套红装赌速")
                if is_spd_set
                else (mid["epic_other_set"], (8, 12, 14, 16, 18), "非速度红装赌速")
            )
            if is_epic
            else (
                (mid["heroic_wh"], (8, 11, 14, 14, 16), "紫装武/头赌速")
                if is_wh
                else (mid["heroic_other"], (8, 12, 14, 15, 17), "紫装非武头赌速")
            )
        )
        req = cuts[stage]
        passed, is_s, rule, vtext = (
            cur_spd >= req,
            cur_spd >= s_cuts[stage // 3 - 1],
            f"{pfx}(+{stage}≥{req}速)",
            f"🔥赌速达标(当前{cur_spd}速 >= +{stage}红线{req}速)",
        )

    if not passed:
        return {"passed": False, "tier": "B级/止损", "action": "赌速止损", "rule": rule, "verdict_text": ""}
    spd_sc = (
        cur_spd * 4.2
        + chances * (3.5 if eff_lv >= 88 else 3.0) * 1.8
        + SPEED_CHASE_BONUS_SETS.get(set_en, 0.0)
        + (8.0 if is_epic else 0.0)
        + (3.0 if reforgeable else 0.0)
        + (10.0 if force_max else 0.0)
        - (6.0 if is_flat_r and not force_max else 0.0)
    )
    return {
        "passed": True,
        "tier": "S级赌速胚子" if (force_max or is_s) else "A级值得赌速",
        "action": "直接拉满并重铸" if force_max else ("强赌速度" if is_s else "试强化/继续追速"),
        "rule": rule,
        "verdict_text": vtext,
        "force_max_reforge": force_max,
        "speed_score": round(spd_sc, 1),
        "speed_roll_chances": chances,
        "max_possible_spd_15": max_pos,
        "max_possible_reforged_spd": max_ref,
        "reason": f"{rule}；+{enh}当前{cur_spd}速，剩{chances}次跳速机会，理论极限{max_pos}速(重铸可达{max_ref}速)",
    }


def _eval_k_rules(
    p: tuple[Any, ...],
    cur_es: float,
    yellow_es: float,
    stage: int,
    hard_conf: bool,
    bad_r: bool,
    er_split: bool,
    b: dict[str, Any],
) -> list[tuple[str, str]]:
    min_st, req_y, c_arr, k8_mgs, k1, k2, k3, k4, k5, k6, k7, k8 = b["k_fast"]
    if stage < min_st and p[14] < k8_mgs:
        return []
    vals, set_en, mt, is_r = p[21], p[7], p[8], p[6] in _RIGHT_SLOTS
    atk_p, hp_p, def_p, eff_p, res_p, cr, cd, spd = (
        vals[0],
        vals[1],
        vals[2],
        vals[3],
        vals[4],
        vals[5],
        vals[6],
        vals[7],
    )
    hits: list[tuple[str, str]] = []
    if stage >= min_st and (cur_es >= yellow_es or not req_y) and not hard_conf and not bad_r and not er_split:
        cc = c_arr[15 if stage >= 15 else stage]
        if atk_p >= cc or hp_p >= cc or def_p >= cc or eff_p >= cc or res_p >= cc or cd >= cc:
            w_t = b["w_tuple"]
            crit_sc = cr * w_t[5] + cd * w_t[6]
            if (
                (atk_p >= cc or cd >= cc)
                and (cr == 0 or not k1[1])
                and (atk_p + cd) >= max(k1[2], cc + k1[3])
                and set_en not in k1[4]
                and (not is_r or mt not in k1[5])
            ):
                hits.append(("K1", f"{k1[0]}（零暴击, 攻%{int(atk_p)}%+爆伤{int(cd)}%，ES {cur_es}≥黄灯{yellow_es}）"))
            if (
                atk_p >= cc
                and (cr == 0 or not k2[1])
                and (cd == 0 or not k2[2])
                and (hp_p + def_p + spd * w_t[7] + eff_p + res_p) >= k2[3]
                and set_en not in k2[4]
                and (not is_r or mt not in k2[5])
            ):
                hits.append(("K2", f"{k2[0]}（零双暴, 攻%+{int(atk_p)}%≥{int(cc)}%，ES {cur_es}≥黄灯{yellow_es}）"))
            if (
                hp_p >= cc
                and (atk_p == 0 or not k3[1])
                and crit_sc >= k3[2]
                and set_en not in k3[3]
                and (not is_r or mt not in k3[4])
            ):
                hits.append(
                    ("K3", f"{k3[0]}（零攻击, 生命%+{int(hp_p)}%≥{int(cc)}%+双暴，ES {cur_es}≥黄灯{yellow_es}）")
                )
            if (
                def_p >= cc
                and ((k4_c := crit_sc >= k4[1]) or (hp_p + res_p) >= k4[2])
                and set_en not in k4[3]
                and (not is_r or (mt not in k4[4] and (k4_c or mt not in k4[5])))
            ):
                hits.append(
                    (
                        "K4",
                        f"{k4[0]}（{'防核双暴' if k4_c else '防血抗反手'}, 防御%+{int(def_p)}%≥{int(cc)}%，ES {cur_es}≥黄灯{yellow_es}）",
                    )
                )
            if (
                eff_p >= cc
                and (spd >= k5[1] or atk_p >= k5[2] or crit_sc >= k5[3])
                and set_en not in k5[4]
                and (not is_r or mt not in k5[5])
            ):
                hits.append(("K5", f"{k5[0]}（命中%+{int(eff_p)}%≥{int(cc)}%，ES {cur_es}≥黄灯{yellow_es}）"))
            if (
                res_p >= cc
                and any(vals[si] >= k6[1] for si in k6[2])
                and set_en not in k6[3]
                and (not is_r or mt not in k6[4])
            ):
                hits.append(("K6", f"{k6[0]}（抗性%+{int(res_p)}%≥{int(cc)}%，ES {cur_es}≥黄灯{yellow_es}）"))
            if (
                (hp_p >= cc or def_p >= cc)
                and set_en in k7[1]
                and (bsum := hp_p + def_p + res_p + eff_p) >= k7[2]
                and (not is_r or mt in k7[3])
            ):
                hits.append(("K7", f"{k7[0]}（血%+防%+抗%+命%={int(bsum)}%，ES {cur_es}≥黄灯{yellow_es}）"))
    k8_pct, k8_cd, k8_cr, k8_spd = k8[1] if stage <= 9 else k8[2]
    if spd >= k8_spd:
        hits.append(("K8", f"{k8[0]}（速度+{int(spd)}≥{int(k8_spd)}，无视黄灯分）"))
    elif cd >= k8_cd:
        hits.append(("K8", f"{k8[0]}（爆伤+{int(cd)}%≥{int(k8_cd)}%，无视黄灯分）"))
    elif cr >= k8_cr:
        hits.append(("K8", f"{k8[0]}（暴击+{int(cr)}%≥{int(k8_cr)}%，无视黄灯分）"))
    elif atk_p >= k8_pct or hp_p >= k8_pct or def_p >= k8_pct or eff_p >= k8_pct or res_p >= k8_pct:
        ml, mv = max(
            (("攻击%", atk_p), ("生命%", hp_p), ("防御%", def_p), ("效果命中%", eff_p), ("效果抗性%", res_p)),
            key=lambda x: x[1],
        )
        hits.append(("K8", f"{k8[0]}（{ml}+{int(mv)}%≥{int(k8_pct)}%，无视黄灯分）"))
    return hits


def _sanitize_mod(mod_info: dict[str, Any], *, inplace: bool = False) -> dict[str, Any]:
    out = mod_info if inplace else mod_info.copy()
    if out["recommended"] or out["high_mod_potential"]:
        out["suggestion"] = "装备已判止损，不建议使用属性变换石"
    out["recommended"] = out["high_mod_potential"] = False
    return out


def _evaluate_piece_parsed(
    p: tuple[Any, ...],
    b: dict[str, Any],
    prof: dict[str, Any],
    set_counts: dict[str, Any] | None,
    slot_set_counts: dict[tuple[str, str], int] | None,
    *,
    include_mod: bool = True,
) -> dict[str, Any]:
    (
        raw,
        eff_lv,
        _,
        rank,
        enh,
        stage,
        gear,
        set_en,
        mt,
        main_bit,
        mslot,
        locked,
        _,
        ref_now,
        gs,
        es,
        spd_f,
        spd_i,
        ref_gs,
        ref_es,
        ref_spd,
        _,
        _,
        nf_mask,
        unk_nf,
        flat_cnt,
        _,
        _,
        _,
        _,
        eff_rolls,
        _,
        res_rolls,
        ff_rolls,
        _,
        subs_info,
    ) = p
    if (
        set_counts is None
        and slot_set_counts is None
        and (tmap := prof.get("_tier_map"))
        and prof.get("_tier_sig") == (prof["calibrated"], id(prof["_set_counts"]), id(prof["_slot_set_counts"]))
        and (sc_hit := tmap.get((set_en, gear))) is not None
    ):
        scarcity = sc_hit
    else:
        scarcity = _classify_set_tier(
            set_en, gear, prof, b, set_counts=set_counts, slot_set_counts=slot_set_counts, fallback_default_scarce=True
        )
    disposal = ("萃取" if eff_lv >= 85 else "出售或萃取") if enh == 0 else "出售换金币+强化粉"
    scarce_tol, set_zh = b["scarce_yellow_tolerance"], b["set_zh"]
    mod_adv = (
        (
            _recommend_mod_gem_fast(p, b)
            if (enh >= 9 and eff_lv >= 85 and (rank == "Epic" or rank == "Heroic") and subs_info)
            else _mod_ineligible_empty(raw, eff_lv, rank, enh, gs, ref_es)
        )
        if include_mod
        else _EMPTY_MOD_BASE
    )
    archetypes: list[str] = []

    if rank != "Epic" and rank != "Heroic":
        verdict = f"❌止损(品质为{RANK_ZH.get(rank, rank)}装，直接淘汰，建议{disposal})"
    elif enh >= 15 and eff_lv >= 85:
        cull_es = float(prof.get("reforge_min_es", REFORGE_MIN_ES_DEFAULT))
        cull_p5 = prof["_cull_p5"] if "_cull_p5" in prof else round(cull_es + 5.0, 1)
        cuts_m = prof.get("_slot_spd_cuts")
        slot_cut = (
            cuts_m.get(gear, 12 if gear in _WH_SLOTS else 13)
            if cuts_m
            else int(
                (prof.get("slot_speed_lines") or {})
                .get(gear, {})
                .get("spd_protect_line", 12 if gear in _WH_SLOTS else 13)
            )
        )
        high_spd = spd_i >= REFORGE_MIN_SPEED_HARD_PROTECT or ref_spd >= slot_cut
        scarce_p15 = scarcity in ("unknown", "scarce") or (
            set_en in b["relaxed_plus0_sets"] and gear == "Boots" and main_bit == BIT_SPD
        )
        k_cut = (
            (prof["_cull_mtol"] if "_cull_mtol" in prof else round(cull_es - scarce_tol, 1))
            if scarcity in ("scarce", "unknown")
            else cull_es
        )
        strong_conf = (set_en == "TorrentSet" and mt in b["torrent_mains"]) or (
            set_en in b["pure_offense_sets"] and mt in b["pure_offense_mains"]
        )
        k_hits = _eval_k_rules(
            p,
            ref_es,
            k_cut,
            15,
            strong_conf,
            gear in _RIGHT_SLOTS and bool(main_bit & FLAT_MASK),
            eff_rolls >= 2 and res_rolls >= 2,
            b,
        )
        if k_hits:
            archetypes = [d for _, d in k_hits]
        es_lbl = "重铸后ES" if ref_now else "成品ES"
        mtag = (
            f"｜💎高变换潜能(换「{mod_adv['source_stat_zh']}」->「{mod_adv['target_stat_zh']}」有效GS≈{mod_adv['post_mod_effective_gs']})"
            if mod_adv["high_mod_potential"]
            else ""
        )
        if high_spd:
            verdict = f"🔥+15高速保护(当前{int(spd_f)}速/重铸后{ref_spd}速，{es_lbl}={ref_es}){mtag}"
        elif k_hits and k_hits[-1][0] == "K8":
            verdict = f"💎+15单条极值保底({es_lbl}={ref_es}，命中K8极值，建议锁定留作特化散件){mtag}"
        elif ref_es >= cull_p5:
            verdict = f"✅+15成品保留({es_lbl}={ref_es} >= {cull_p5}){mtag}"
        elif ref_es >= cull_es:
            verdict = f"⚠️+15重铸边缘观察({es_lbl}={ref_es}，处于{cull_es:.1f}-{cull_es + 4.9:.1f}区间，按需保留){mtag}"
        elif scarce_p15:
            tag_u = (
                f"{f'未知新套装:{set_en}(请核对版本更新)' if set_en and set_en not in set_zh else set_zh.get(set_en, set_en)}，"
                if scarcity == "unknown"
                else ""
            )
            verdict = f"⚠️+15稀缺套保护({tag_u}{es_lbl}={ref_es} < 淘汰线{cull_es:.1f}，稀缺/缺位保底，人工复核){mtag}"
        else:
            if not include_mod and subs_info:
                mod_adv = _recommend_mod_gem_fast(p, b)
                if mod_adv["high_mod_potential"]:
                    mtag = (
                        f"｜💎高变换潜能(换「{mod_adv['source_stat_zh']}」->「{mod_adv['target_stat_zh']}」"
                        f"有效GS≈{mod_adv['post_mod_effective_gs']})"
                    )
            if mod_adv["high_mod_potential"] and mod_adv["post_mod_reforged_es"] >= cull_es:
                verdict = (
                    f"⚠️+15高变换潜能观察({es_lbl}={ref_es}，"
                    f"打变换石后预计ES={mod_adv['post_mod_reforged_es']} >= {cull_es:.1f}){mtag}"
                )
            else:
                eq15 = bool((eqs := str(raw.get("ingameEquippedId") or "").strip()) and eqs != "undefined")
                disp15 = (
                    "已穿戴旧+15零占格，默认原样保留在角色身上不拆卖"
                    if eq15
                    else "无主+15优先梯次下放给PvE/2线/仓管零占格穿戴，实在溢出才可选出售"
                )
                verdict = f"❌止损(+15{es_lbl}={ref_es} < 淘汰线{cull_es:.1f}且无高速/K8/稀缺保底；{disp15})"
    else:
        delta0 = float(prof.get("plus0_strictness_delta", 0.0))
        spd_eval = (
            _eval_speed_track(p, False, GEAR_ZH.get(gear, gear), delta0, b) if (spd_i > 0 and gear != "Boots") else None
        )
        spd_v = spd_eval["verdict_text"] if (spd_eval and spd_eval["passed"]) else None
        flat_r = gear in _RIGHT_SLOTS and bool(main_bit & FLAT_MASK)
        strong_conf = (set_en == "TorrentSet" and mt in b["torrent_mains"]) or (
            set_en in b["pure_offense_sets"] and mt in b["pure_offense_mains"]
        )
        if eff_lv <= 84 and 0 <= enh < 15:
            verdict = (
                f"{spd_v}，优先继续强化"
                if spd_v
                else f"❌止损(Lv{eff_lv}<=84的+{enh}未满级胚且未达赌速线，建议{disposal})"
            )
        elif flat_r:
            verdict = (
                f"{spd_v}{'，必须锁定继续强化' if (spd_eval and spd_eval.get('force_max_reforge')) else '，优先继续强化'}"
                if spd_v
                else f"❌止损(右三件固值主属且未达赌速线，建议{disposal})"
            )
        elif strong_conf:
            if spd_v and (spd_f >= 4 if stage == 0 else True):
                verdict = f"{spd_v}，优先继续强化"
            else:
                set_lbl = (
                    f"未知新套装:{set_en}(请核对版本更新)"
                    if (set_en and set_en not in set_zh)
                    else set_zh.get(set_en, set_en)
                )
                verdict = f"❌止损(套装与主属强冲突：{set_lbl}配{STAT_ZH.get(mt, mt)}且无4速赌速，建议{disposal})"
        else:
            green_es, yellow_es, _ = _track_a_thresholds(p, stage, 0, scarcity, delta0, b)
            er_split = enh >= 6 and eff_rolls >= 2 and res_rolls >= 2
            k_y = round(yellow_es - scarce_tol, 1) if scarcity in ("scarce", "unknown") else yellow_es
            k_hits = (
                _eval_k_rules(p, es, k_y, stage, strong_conf, flat_r, er_split, b)
                if (stage >= 6 or gs >= b["k_fast"][3])
                else []
            )
            if k_hits:
                archetypes = [d for _, d in k_hits]
            has_k8 = bool(k_hits) and k_hits[-1][0] == "K8"
            nf3_ok = unk_nf == 0 and mslot < 8 and b["nf3_lut"][(nf_mask << 3) | mslot]
            p0_syn = mslot < 8 and b["p0_lut"][(nf_mask << 3) | mslot]

            if spd_v:
                verdict = f"{spd_v}，优先继续强化"
            elif flat_cnt >= 2:
                verdict, archetypes = f"❌止损(双固定值副词条且无赌速，建议{disposal})", []
            elif er_split and not has_k8:
                verdict, archetypes = f"❌止损(命中与抗性双向分叉：+{stage}命/抗均有跳点 rolls>=2，建议{disposal})", []
            elif rank == "Heroic" and stage == 0 and (flat_cnt >= 1 or not nf3_ok):
                verdict, archetypes = (
                    (
                        f"❌止损(紫装+0非赌速含固定值副词条，建议{disposal})"
                        if flat_cnt >= 1
                        else f"❌止损(紫装+0非赌速3条副词条未同向协同，建议{disposal})"
                    ),
                    [],
                )
            elif (
                rank == "Heroic"
                and stage in (3, 6, 9)
                and (flat_cnt >= 1 or not nf3_ok)
                and not archetypes
                and not has_k8
            ):
                if scarcity == "unknown":
                    verdict = f"⚠️稀缺套观察(未知新套装:{set_en}(请核对版本更新)+{stage}紫装词条偏散，人工复核)"
                elif scarcity == "scarce" and es >= k_y:
                    verdict = f"⚠️稀缺套观察(紫装+{stage}无赌速且词条偏散，人工复核)"
                elif stage == 9 and spd_f >= 10:
                    verdict = f"⚠️黄灯观望(紫装+9高基速{int(spd_f)}速，词条偏散，人工复核)"
                else:
                    why = "含固定值副词条" if flat_cnt >= 1 else "3条副词条未同向协同"
                    verdict = f"❌止损(紫装+{stage}未达赌速线且{why}，建议{disposal})"
            elif (
                flat_cnt == 1
                and rank == "Epic"
                and eff_lv >= 85
                and not has_k8
                and stage == 0
                and (
                    not nf3_ok
                    or es
                    < round(
                        (b["epic88_single_flat_plus0"] if eff_lv >= 88 else b["epic85_p0"]["single_flat"]) + delta0, 1
                    )
                )
            ):
                lt, sf_c0 = (
                    ("85" if eff_lv == 85 else f"Lv{eff_lv}"),
                    round(
                        (b["epic88_single_flat_plus0"] if eff_lv >= 88 else b["epic85_p0"]["single_flat"]) + delta0, 1
                    ),
                )
                verdict, archetypes = (
                    (
                        f"❌止损(单固定值{lt}红其余3条未同向协同，建议{disposal})"
                        if not nf3_ok
                        else f"❌止损(单固定值{lt}红+0估ES={es} < 单固门槛{sf_c0}，建议{disposal})"
                    ),
                    [],
                )
            elif (
                flat_cnt == 1
                and rank == "Epic"
                and eff_lv >= 85
                and not has_k8
                and stage in (3, 6, 9, 12)
                and (ff_rolls >= 2 or (es < green_es and not (es >= k_y and archetypes)))
            ):
                lt = "85" if eff_lv == 85 else f"Lv{eff_lv}"
                if ff_rolls >= 2:
                    verdict, archetypes = (
                        f"❌止损(单固定值{lt}红+{stage}固定值已吸收跳数 rolls={ff_rolls}>=2，建议{disposal})",
                        [],
                    )
                elif scarcity in ("scarce", "unknown") and es >= round(yellow_es - scarce_tol, 1):
                    if scarcity == "unknown":
                        sc_lbl = f"未知新套装:{set_en}(请核对版本更新)" if set_en not in set_zh else set_zh[set_en]
                    else:
                        sc_lbl = "稀缺套"
                    verdict = f"⚠️稀缺套人工确认({sc_lbl}单固定值0跳+{stage}估ES={es}，接近绿/黄线，人工复核)"
                else:
                    verdict, archetypes = (
                        f"❌止损(单固定值{lt}红+{stage}估ES={es}未达绿线{green_es}且无跨界保底，建议{disposal})",
                        [],
                    )
            elif rank == "Epic" and stage == 0 and flat_cnt == 0 and not p0_syn:
                archetypes = []
                verdict = (
                    f"⚠️稀缺套观察(未知新套装:{set_en}(请核对版本更新)词条偏散，人工复核)"
                    if scarcity == "unknown"
                    else (
                        "⚠️稀缺套观察(词条偏散，人工复核)"
                        if (scarcity == "scarce" and es >= k_y)
                        else f"❌止损(无固值词条分裂四不像，建议{disposal})"
                    )
                )
            elif (
                rank == "Epic"
                and stage in (3, 6, 9, 12)
                and flat_cnt == 0
                and not p0_syn
                and not archetypes
                and not has_k8
            ):
                if scarcity == "unknown":
                    verdict = f"⚠️稀缺套观察(未知新套装:{set_en}(请核对版本更新)+{stage}词条偏散，人工复核)"
                elif scarcity == "scarce" and es >= k_y:
                    verdict = f"⚠️稀缺套观察(+{stage}无赌速且词条分裂，人工复核)"
                else:
                    verdict = f"❌止损(+{stage}无赌速且无固值词条分裂四不像，建议{disposal})"
            else:
                mtag = (
                    f"｜💎高变换潜能(换「{mod_adv['source_stat_zh']}」->「{mod_adv['target_stat_zh']}」有效GS≈{mod_adv['post_mod_effective_gs']})"
                    if mod_adv["high_mod_potential"]
                    else ""
                )
                if es >= green_es:
                    verdict = f"✅绿灯继续强(估ES={es} >= +{stage}绿线{green_es}){mtag}"
                elif es >= yellow_es:
                    verdict = (
                        f"💎黄灯+跨界保留(估ES={es}，可留给跨界/后续角色){mtag}"
                        if archetypes
                        else f"⚠️黄灯观望(估ES={es}，仅当词条高度协同或稀缺套才继续){mtag}"
                    )
                elif has_k8:
                    verdict = f"💎单条极值保底(估ES={es}，命中K8极值，建议锁定留作特化散件)"
                elif scarcity in ("scarce", "unknown") and es >= round(yellow_es - scarce_tol, 1):
                    tag = f"未知新套装:{set_en}(请核对版本更新)，" if scarcity == "unknown" else ""
                    verdict = (
                        f"💎稀缺套+跨界保留({tag}估ES={es}，距+{stage}黄线{yellow_es}差<={scarce_tol}分，稀缺宽容命中跨界保底){mtag}"
                        if archetypes
                        else f"⚠️稀缺套人工确认({tag}估ES={es}，距+{stage}黄线{yellow_es}差<={scarce_tol}分，稀缺保护){mtag}"
                    )
                else:
                    verdict = f"❌红灯止损(估ES={es} < +{stage}黄线{yellow_es}，建议{disposal})"

    if scarcity == "unknown" and verdict[0] == "❌" and (rank == "Epic" or rank == "Heroic"):
        unk_lbl = f"未知新套装:{set_en}(请核对版本更新)" if set_en not in set_zh else set_zh[set_en]
        verdict = f"⚠️未知新套装保护({unk_lbl}，绝不误杀，请人工复核；原判:{verdict})"
    mod_out = (
        _sanitize_mod(mod_adv, inplace=(mod_adv is not _EMPTY_MOD_BASE))
        if (verdict[0] == "❌" and mod_adv is not _EMPTY_MOD_BASE)
        else mod_adv
    )
    return {
        "verdict": verdict,
        "es": es,
        "gs": gs,
        "spd": int(spd_f),
        "effective_level": eff_lv,
        "archetypes": archetypes,
        "locked": locked,
        "scarcity": scarcity,
        "account_stage": prof["stage"],
        "reforged_gs": ref_gs,
        "reforged_es": ref_es,
        "reforged_spd": ref_spd,
        "mod_advice": mod_out,
        "mod_potential": mod_out,
        "rules_source": b["source"],
        "rule_version": b["rule_version"],
        "game_baseline": b["game_baseline"],
    }


def evaluate_piece(
    item: dict[str, Any],
    *,
    set_counts: dict[str, Any] | None = None,
    slot_set_counts: dict[tuple[str, str], int] | None = None,
    profile: dict[str, Any] | None = None,
    stage: str = "mid_late",
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    b = _get_rules_bundle(rules, rules_path)
    return _evaluate_piece_parsed(
        _parse_item(item, b, "Weapon", True),
        b,
        profile if profile is not None else _default_profile(b, stage),
        set_counts,
        slot_set_counts,
    )


def evaluate_batch(
    items: list[dict[str, Any]],
    *,
    set_counts: dict[str, Any] | None = None,
    slot_set_counts: dict[tuple[str, str], int] | None = None,
    profile: dict[str, Any] | None = None,
    stage: str = "mid_late",
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
    include_mod_potential: bool = True,
) -> list[dict[str, Any]]:
    b = _get_rules_bundle(rules, rules_path)
    prof = (
        profile
        if profile is not None
        else (build_account_profile(items, rules={"_compiled_bundle": b}) if items else _default_profile(b, stage))
    )
    return [
        _evaluate_piece_parsed(
            _parse_item(it, b, "Weapon", include_mod_potential),
            b,
            prof,
            set_counts,
            slot_set_counts,
            include_mod=include_mod_potential,
        )
        for it in items
    ]


def evaluate_enhance_and_reforge(
    raw_items: list[dict[str, Any]],
    catalog: GameCatalog,
    *,
    min_level: int = 85,
    min_enhance: int = 0,
    max_enhance: int = 12,
    top_n: int = 15,
    include_equipped: bool = True,
    target_gs_reforged: int = 66,
    account_profile: dict[str, Any] | None = None,
    herodata_status: dict[str, Any] | None = None,
    rules: dict[str, Any] | None = None,
    rules_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    b = _get_rules_bundle(rules, rules_path)
    known = b["known_sets"]
    parsed = [_parse_item(raw_it, b, "", True) for raw_it in raw_items]
    if account_profile is None:
        sc_a: Counter[str] = Counter()
        ssc_a: Counter[tuple[str, str]] = Counter()
        lv85_gs: list[float] = []
        lv90_c = 0
        spds: dict[str, list[int]] = {sl: [] for sl in ALL_SLOTS}
        unk_a: set[str] = set()
        for p in parsed:
            sn, gr = p[7], p[6]
            if sn:
                sc_a[sn] += 1
                if sn not in known:
                    unk_a.add(sn)
                if gr:
                    ssc_a[(sn, gr)] += 1
            if p[1] >= 90:
                lv90_c += 1
            if p[1] >= 85 and p[4] >= 15:
                lv85_gs.append(p[14])
            if gr in spds:
                spds[gr].append(p[17])
        profile = _build_profile_core(len(parsed), sc_a, ssc_a, lv85_gs, lv90_c, spds, unk_a, catalog, b, False, None)
    else:
        profile = account_profile

    g_zh = {g: catalog.gear_zh(g) for g in ALL_SLOTS}
    r_zh = {r: catalog.rank_zh(r) for r in RANK_ZH}
    s_zh = {s: catalog.stat_zh(s) for s in STAT_LIST}
    s_zh_pct = {s: (catalog.stat_zh(s), "%" if "Percent" in s else "") for s in STAT_LIST}
    set_zh_c: dict[str, str] = {}
    hero_zh_c: dict[str, str] = {}

    def _set_zh(sn: str) -> str:
        if sn and sn not in known:
            return f"未知新套装({sn})"
        return set_zh_c[sn] if sn in set_zh_c else set_zh_c.setdefault(sn, catalog.set_zh(sn))

    def _brief(
        p: tuple[Any, ...], item_id: str, set_tier: str, mod_adv: dict[str, Any], extra: dict[str, Any]
    ) -> dict[str, Any]:
        it, eff_lv, lv_corr, _, enh, _, gear, set_en, mt, _, _, locked, _, _, gs, es, _, spd_i, ref_gs, ref_es = p[:20]
        main, rr, eq_by = it.get("main") or {}, str(it.get("rank") or ""), it.get("equippedByName")
        is_unk = bool(set_en) and set_en not in known
        hz = (
            None
            if not eq_by
            else (hero_zh_c[eq_by] if eq_by in hero_zh_c else hero_zh_c.setdefault(eq_by, catalog.hero_zh(eq_by)))
        )
        subs_zh: list[str] = []
        for s in it.get("substats") or ():
            st = s.get("type") or ""
            zh_lbl, pct_suffix = (
                s_zh_pct[st] if st in s_zh_pct else (catalog.stat_zh(st), "%" if "Percent" in st else "")
            )
            mf = s.get("modified")
            mod_tag = "[已换]" if (mf is True or (mf and mf is not False and _as_bool(mf))) else ""
            subs_zh.append(f"{zh_lbl}+{s.get('value', 0)}{pct_suffix}{mod_tag}")
        st_f = it.get("storage")
        br: dict[str, Any] = {
            "id": item_id,
            "code": it.get("code"),
            "gear": gear,
            "gear_zh": g_zh.get(gear) or catalog.gear_zh(gear),
            "set": set_en,
            "set_zh": _set_zh(set_en),
            "set_category": "未知新套装" if is_unk else SET_EVAL_CATEGORY.get(set_en, "常规"),
            "set_tier": set_tier,
            "rank": rr,
            "rank_zh": r_zh.get(rr) or catalog.rank_zh(rr),
            "level": eff_lv,
            "enhance": enh,
            "main_stat": f"{s_zh.get(mt) or catalog.stat_zh(mt)} {main.get('value', 0)}",
            "substats_zh": subs_zh,
            "es": es,
            "reforged_es": ref_es,
            "score_unit": "ES(游戏内估算)",
            "gs": gs,
            "reforged_gs": ref_gs,
            "speed": spd_i,
            "equipped_by": eq_by,
            "equipped_by_zh": hz,
            "locked": locked,
            "storage": True if st_f is True else (bool(_as_bool(st_f)) if (st_f and st_f is not False) else False),
            "mod_advice": mod_adv,
        }
        if lv_corr:
            br["raw_level"], br["level_corrected"], br["level_note"] = (
                int(it.get("level") or 0),
                True,
                "Origin赠送Lv78成品(raw=56修正)",
            )
        if is_unk:
            br["unknown_set_warning"] = "未知新套装，建议同步上游数据"
        br.update(extra)
        return br

    normal_cands, manual_cands, stoploss_cands, speed_cands, reforge_cands, retire_cands, mod_cands = (
        [] for _ in range(7)
    )
    scanned = esh1_cnt = total_esh1 = ref_low_es = locked_cnt = total_locked = high_mod_cnt = 0
    ref_min_es, plus0_delta = (
        float(profile.get("reforge_min_es", REFORGE_MIN_ES_DEFAULT)),
        float(profile.get("plus0_strictness_delta", 0.0)),
    )
    cuts_m, slot_lines = profile.get("_slot_spd_cuts"), profile.get("slot_speed_lines") or {}
    tmap = (
        profile.get("_tier_map")
        if profile.get("_tier_sig")
        == (profile.get("calibrated"), id(profile.get("_set_counts")), id(profile.get("_slot_set_counts")))
        else None
    )
    scarce_grace, min_p15_gs, min_p15_spd = b["scarce_yellow_tolerance"], b["mg_params"][7], b["mg_params"][8]
    rel_sets, pure_off, pure_off_m, tor_m = (
        b["relaxed_plus0_sets"],
        b["pure_offense_sets"],
        b["pure_offense_mains"],
        b["torrent_mains"],
    )

    for p in parsed:
        (
            it,
            eff_lv,
            lv_corr,
            rank,
            enh,
            stage_raw,
            gear,
            set_en,
            mt,
            main_bit,
            mslot,
            locked,
            reforgeable,
            ref_now,
            gs,
            es,
            _,
            spd_i,
            ref_gs,
            ref_es,
            ref_spd,
            _,
            sub_mask,
            nf_mask,
            unk_nf,
            flat_cnt,
            _,
            _,
            _,
            eff_raw,
            eff_rolls,
            res_raw,
            res_rolls,
            ff_rolls,
            _,
            subs_info,
        ) = p
        if lv_corr:
            total_esh1 += 1
        if locked:
            total_locked += 1
        eq_id = it.get("ingameEquippedId")
        equipped = bool(it.get("equippedById")) or (bool(eq_id) and str(eq_id) not in ("undefined", "None", "null"))
        if not include_equipped and equipped:
            continue
        scanned += 1
        esh1_cnt += int(lv_corr)
        locked_cnt += int(locked)
        set_tier = (
            tmap[(set_en, gear)] if (tmap and (set_en, gear) in tmap) else _classify_set_tier(set_en, gear, profile, b)
        )
        is_unk, is_scarce = (set_tier == "unknown"), (set_tier == "scarce" or set_tier == "unknown")
        item_id = str(it["id"]) if it.get("id") else str(uuid.uuid4())

        if enh >= 15:
            slot_cut = (
                cuts_m.get(gear, REFORGE_MIN_SPEED_HARD_PROTECT)
                if cuts_m
                else int(slot_lines.get(gear, {}).get("spd_protect_line", REFORGE_MIN_SPEED_HARD_PROTECT))
            )
            high_spd_15 = spd_i >= REFORGE_MIN_SPEED_HARD_PROTECT or ref_spd >= slot_cut
            p15_scarce = is_scarce or (set_en in rel_sets and gear == "Boots" and main_bit == BIT_SPD)
            is_ref_cand = ref_now and (rank == "Epic" or rank == "Heroic")
            may_mod = (
                eff_lv >= 85 and (rank == "Epic" or rank == "Heroic") and (gs >= min_p15_gs or spd_i >= min_p15_spd)
            )
            may_retire = (not equipped) and (not locked) and (not high_spd_15) and (not is_unk)
            if not (is_ref_cand or may_mod or may_retire):
                continue

            mod_adv = (
                _recommend_mod_gem_fast(p, b)
                if (eff_lv >= 85 and (rank == "Epic" or rank == "Heroic") and subs_info)
                else _mod_ineligible_empty(it, eff_lv, rank, enh, gs, ref_es)
            )
            k_cut = round(ref_min_es - scarce_grace, 1) if is_scarce else ref_min_es
            strong_conf = (set_en == "TorrentSet" and mt in tor_m) or (set_en in pure_off and mt in pure_off_m)
            k_hits_15 = _eval_k_rules(
                p,
                ref_es,
                k_cut,
                15,
                strong_conf,
                gear in _RIGHT_SLOTS and bool(main_bit & FLAT_MASK),
                eff_rolls >= 2 and res_rolls >= 2,
                b,
            )
            has_k8_15 = bool(k_hits_15) and k_hits_15[-1][0] == "K8"
            p15_resc = bool(mod_adv["high_mod_potential"] and mod_adv["post_mod_reforged_es"] >= ref_min_es)
            p15_stop = (rank != "Epic" and rank != "Heroic") or (
                eff_lv >= 85
                and not high_spd_15
                and not has_k8_15
                and ref_es < ref_min_es
                and not p15_scarce
                and not p15_resc
            )
            bmod = _sanitize_mod(mod_adv) if p15_stop else mod_adv

            if may_mod and not p15_stop and bmod["recommended"]:
                if bmod["high_mod_potential"]:
                    high_mod_cnt += 1
                mod_cands.append(
                    (
                        (
                            1 if bmod["high_mod_potential"] else 0,
                            -bmod["source_rolls"],
                            bmod["effective_gs_gain"],
                            bmod["net_total_gs_delta"],
                            bmod["post_mod_effective_gs"],
                        ),
                        p,
                        item_id,
                        set_tier,
                        bmod,
                        {k: bmod[k] for k in _MOD_COPY_KEYS},
                    )
                )

            if is_ref_cand:
                gs_g, spd_g = round(ref_gs - gs, 1), ref_spd - spd_i
                if ref_es < ref_min_es and not high_spd_15 and not is_unk:
                    ref_low_es += 1
                    if may_retire and not has_k8_15 and not p15_scarce and not p15_resc:
                        retire_cands.append(
                            (
                                (ref_es, spd_i),
                                p,
                                item_id,
                                set_tier,
                                _sanitize_mod(mod_adv),
                                {
                                    "action": "可淘汰低分+15",
                                    "reforged_speed": ref_spd,
                                    "reason": (
                                        f"Lv90重铸预期ES={ref_es}<{ref_min_es} "
                                        f"且速度({spd_i}->{ref_spd})未达保护线({slot_cut})，"
                                        "无K8/稀缺保底，未穿戴且未锁定，建议逐步清退"
                                    ),
                                },
                            )
                        )
                    continue
                arch_name, synergy, main_mult = _best_archetype_synergy_fast(p, b)
                mb_val = (
                    10.0
                    if (gear == "Boots" and main_bit == BIT_SPD)
                    else (4.0 if (gear in _RIGHT_SLOTS and mt in GOOD_RIGHT_MAINS.get(gear, ())) else 0.0)
                )
                pscore = (
                    (
                        ref_gs * 1.15
                        + gs_g * 1.8
                        + spd_g * 4.5
                        + (ref_spd * 0.7 if high_spd_15 else 0.0)
                        + mb_val
                        + (5.0 if equipped else 0.0)
                        + SPEED_CHASE_BONUS_SETS.get(set_en, 0.0) * 0.4
                    )
                    * (0.65 + 0.35 * synergy)
                    * main_mult
                )
                reasons = [f"重铸后ES {es}->{ref_es} / GS {gs}->{ref_gs}(+{gs_g})"]
                if spd_g > 0 or high_spd_15:
                    reasons.append(
                        f"速度 {spd_i}->{ref_spd}(+{spd_g})"
                        if spd_g > 0
                        else f"高速硬保护(当前{spd_i}/重铸{ref_spd}≥{min(12, slot_cut)})"
                    )
                if gear == "Boots" and main_bit == BIT_SPD:
                    reasons.append("速度主属鞋40->45")
                if equipped:
                    eb = it.get("equippedByName")
                    reasons.append(
                        f"已装备于{hero_zh_c.setdefault(eb, catalog.hero_zh(eb)) if eb else catalog.hero_zh(eb)}"
                    )
                if is_unk:
                    reasons.append("未知新套装，建议同步上游数据")
                if bmod["high_mod_potential"]:
                    reasons.append(
                        f"💎高变换潜能({bmod['source_stat_zh']}->{bmod['target_stat_zh']}，有效GS≈{bmod['post_mod_effective_gs']})"
                    )
                rp = round(pscore, 1)
                reforge_cands.append(
                    (
                        (rp, ref_es, gs_g),
                        p,
                        item_id,
                        set_tier,
                        bmod,
                        {
                            "tier": "S级优先重铸"
                            if (ref_es >= 95.0 or ref_spd >= 18 or pscore >= 115)
                            else (
                                "A级值得重铸" if (ref_es >= 88.0 or ref_spd >= 15 or pscore >= 95) else "B级按需重铸"
                            ),
                            "priority_score": rp,
                            "gs_gain": gs_g,
                            "es_gain": round(ref_es - es, 1),
                            "reforged_speed": ref_spd,
                            "speed_gain": spd_g,
                            "material": _detect_material(it, gear, reforgeable),
                            "archetype": arch_name,
                            "synergy": synergy,
                            "reason": "；".join(reasons),
                        },
                    )
                )
            elif (
                may_retire
                and not has_k8_15
                and (
                    (eff_lv <= 84 and gs < 60.0)
                    or (eff_lv >= 85 and ref_es < ref_min_es and ref_spd < 12 and not p15_scarce and not p15_resc)
                )
            ):
                retire_cands.append(
                    (
                        (ref_es, spd_i),
                        p,
                        item_id,
                        set_tier,
                        _sanitize_mod(mod_adv),
                        {
                            "action": "可淘汰低分+15",
                            "reforged_speed": ref_spd,
                            "reason": (
                                f"Lv{eff_lv}+15 估ES={ref_es}(GS={gs}) 且速度{ref_spd}未达保护线，"
                                "无K8/稀缺保底，未穿戴且未锁定，建议逐步清退"
                            ),
                        },
                    )
                )
            continue

        if (enh < min_enhance or enh > max_enhance) and not (eff_lv <= 84 and 0 <= enh < 15 and min_enhance == 0):
            continue
        mod_adv = (
            _recommend_mod_gem_fast(p, b)
            if (enh >= 9 and eff_lv >= 85 and (rank == "Epic" or rank == "Heroic") and subs_info)
            else _mod_ineligible_empty(it, eff_lv, rank, enh, gs, ref_es)
        )
        if rank in ("Rare", "Good", "Normal"):
            stoploss_cands.append(
                (
                    (es, -enh),
                    p,
                    item_id,
                    set_tier,
                    _sanitize_mod(mod_adv, inplace=True),
                    {
                        "action": "止损分解",
                        "stoploss_type": "低品质拦截",
                        "priority_score": 0.0,
                        "projected_gs_15": gs,
                        "projected_reforged_gs": gs,
                        "projected_es_15": es,
                        "reason": f"低品质拦截：Lv{eff_lv} {r_zh.get(rank) or catalog.rank_zh(rank)}({rank})装备词条上限过低，直接止损",
                    },
                )
            )
            continue
        conf_msg = (
            f"激流套与{s_zh.get(mt) or catalog.stat_zh(mt)}主属强冲突（激流扣生命与血防定位相悖）"
            if (gear in _RIGHT_SLOTS and set_en == "TorrentSet" and mt in tor_m)
            else (
                f"{_set_zh(set_en)}与{s_zh.get(mt) or catalog.stat_zh(mt)}主属强冲突"
                if (gear in _RIGHT_SLOTS and set_en in pure_off and mt in pure_off_m)
                else None
            )
        )
        if eff_lv <= 84:
            se_low = (
                _eval_speed_track(p, bool(conf_msg), g_zh.get(gear) or catalog.gear_zh(gear), plus0_delta, b)
                if (spd_i > 0 and gear != "Boots")
                else None
            )
            if se_low and se_low["passed"]:
                speed_cands.append(
                    (
                        (se_low["speed_score"], spd_i, se_low["max_possible_reforged_spd"]),
                        p,
                        item_id,
                        set_tier,
                        mod_adv,
                        {k: se_low[k] for k in _SPD_COPY_KEYS},
                    )
                )
            elif is_unk:
                manual_cands.append(
                    (
                        (es, enh),
                        p,
                        item_id,
                        set_tier,
                        mod_adv,
                        {
                            "action": "人工复核(未知新套装保护)",
                            "priority_score": 0.0,
                            "reason": f"未知新套装({set_en})默认按稀缺套保护，绝不误杀；建议同步上游数据",
                        },
                    )
                )
            else:
                stoploss_cands.append(
                    (
                        (es, -enh),
                        p,
                        item_id,
                        set_tier,
                        _sanitize_mod(mod_adv, inplace=True),
                        {
                            "action": "止损分解",
                            "stoploss_type": "低等级拦截",
                            "priority_score": 0.0,
                            "projected_gs_15": gs,
                            "projected_reforged_gs": gs,
                            "projected_es_15": es,
                            "reason": (
                                f"低等级拦截：Lv{eff_lv}+{enh}{'（Origin Lv78修正）' if lv_corr else ''} "
                                "(≤Lv84, 0≤enh<15) 且未达高跳赌速线，直接止损"
                            ),
                        },
                    )
                )
            continue
        if eff_lv < min_level:
            continue

        stage, (steps_left, _) = min(stage_raw, 12), _remaining_rolls(rank, enh)
        avg_r, ref_b = (AVG_GS_PER_ROLL_88 if eff_lv >= 88 else AVG_GS_PER_ROLL_85), (11.5 if reforgeable else 0.0)
        proj_gs15 = round(gs + steps_left * avg_r, 1)
        proj_ref_gs = round(proj_gs15 + ref_b, 1)
        me15, me_c = b["es_main_cache"].get((eff_lv, 15)), b["es_main_cache"].get((eff_lv, enh))
        proj_es15 = round(
            es
            + steps_left * avg_r
            + (
                (me15 if me15 is not None else _main_es_slow(eff_lv, 15, b))
                - (me_c if me_c is not None else _main_es_slow(eff_lv, enh, b))
            ),
            1,
        )
        proj_ref_es = round(proj_es15 + (ref_b + 2.5 if reforgeable else 0.0), 1)
        arch_name, synergy, main_mult = _best_archetype_synergy_fast(p, b)
        bad_right, er_split = (
            (gear in GOOD_RIGHT_MAINS and mt not in GOOD_RIGHT_MAINS[gear]),
            (enh >= 6 and eff_rolls >= 2 and res_rolls >= 2),
        )
        green_es, yellow_es, tier_prof = _track_a_thresholds(p, stage, flat_cnt, set_tier, plus0_delta, b)
        spd_eval = (
            _eval_speed_track(p, bool(conf_msg), g_zh.get(gear) or catalog.gear_zh(gear), plus0_delta, b)
            if (spd_i > 0 and gear != "Boots")
            else None
        )
        spd_ok = bool(spd_eval and spd_eval["passed"])
        if spd_ok and spd_eval is not None:
            speed_cands.append(
                (
                    (spd_eval["speed_score"], spd_i, spd_eval["max_possible_reforged_spd"]),
                    p,
                    item_id,
                    set_tier,
                    mod_adv,
                    {k: spd_eval[k] for k in _SPD_COPY_KEYS},
                )
            )

        k_yellow = round(yellow_es - scarce_grace, 1) if is_scarce else yellow_es
        k_hits = (
            _eval_k_rules(p, es, k_yellow, stage, bool(conf_msg), bad_right, er_split, b)
            if (stage >= 6 or gs >= b["k_fast"][3])
            else []
        )
        k8_hit = k_hits[-1] if (k_hits and k_hits[-1][0] == "K8") else None
        primary_k, nf3_ok = (
            (k8_hit or (k_hits[0] if k_hits else None)),
            (unk_nf == 0 and mslot < 8 and b["nf3_lut"][(nf_mask << 3) | mslot]),
        )

        p0_syn = mslot < 8 and b["p0_lut"][(nf_mask << 3) | mslot]
        h0_fail = h_mid_fail = h_mid_manual = h_mid_yellow = sf_fail = sf_manual = None
        if rank == "Heroic" and stage == 0 and not spd_ok:
            hc0 = round(b["heroic_green"][0] + plus0_delta, 1)
            h0_fail = (
                f"Lv{eff_lv}紫装+0非赌速含{flat_cnt}条固定值(要求0固定值)，止损"
                if flat_cnt >= 1
                else (
                    f"Lv{eff_lv}紫装+0非赌速3条副词条不同向协同(或与右三主属不兼容)，止损"
                    if not nf3_ok
                    else (f"Lv{eff_lv}紫装+0非赌速估算ES={es}低于{hc0}，止损" if es < hc0 else None)
                )
            )
        elif (
            rank == "Heroic"
            and stage in (3, 6, 9)
            and not spd_ok
            and (flat_cnt >= 1 or not nf3_ok)
            and not k_hits
        ):
            if is_unk:
                h_mid_manual = f"未知新套装({set_en})+{stage}紫装词条偏散，降级人工复核；建议同步上游数据"
            elif is_scarce and es >= k_yellow:
                h_mid_manual = f"稀缺套({_set_zh(set_en)})紫装+{stage}无赌速且词条偏散，降级人工复核"
            elif stage == 9 and spd_i >= 10:
                h_mid_yellow = f"紫装+9高基速{spd_i}速，词条偏散，人工复核"
            else:
                why = "含固定值副词条" if flat_cnt >= 1 else "3条副词条未同向协同"
                h_mid_fail = f"紫装+{stage}未达赌速线且{why}，直接止损"
        if rank == "Epic" and eff_lv >= 85 and flat_cnt == 1 and k8_hit is None:
            lt = "85" if eff_lv == 85 else f"Lv{eff_lv}"
            if stage == 0:
                sf_cut = round(
                    (b["epic88_single_flat_plus0"] if eff_lv >= 88 else b["epic85_p0"]["single_flat"]) + plus0_delta, 1
                )
                sf_fail = (
                    f"{lt}红装+0含1条固定值且其余3条非同向协同(或与右三主属不兼容)，常规轨止损"
                    if not nf3_ok
                    else (
                        f"{lt}红装+0含1条固定值，估算ES={es}低于单固门槛{sf_cut}，常规轨止损" if es < sf_cut else None
                    )
                )
            elif stage in (3, 6, 9, 12):
                if ff_rolls >= 2:
                    sf_fail = f"单固定值{lt}红+{stage}固定值已吸收跳数(rolls={ff_rolls}≥2)，常规轨止损"
                elif es < green_es and not (es >= k_yellow and k_hits):
                    if is_scarce and es >= round(yellow_es - scarce_grace, 1):
                        sf_manual = f"稀缺套({_set_zh(set_en)})单固定值0跳+{stage}估ES={es}接近绿/黄线，降级人工复核"
                    else:
                        sf_fail = f"单固定值{lt}红+{stage}估ES={es}未达绿线{green_es}且无跨界保底，常规轨止损"

        epic0_uncoh = rank == "Epic" and stage == 0 and flat_cnt == 0 and not spd_ok and not p0_syn
        epic_mid_uncoh = (
            rank == "Epic"
            and stage in (3, 6, 9, 12)
            and flat_cnt == 0
            and not spd_ok
            and not p0_syn
            and not k_hits
        )
        nscore = (proj_ref_es * (0.55 + 0.45 * synergy) + (3.0 if rank == "Epic" else 0.0)) * main_mult
        sl_type = k_code = None
        manual_rev = False
        mnote = (
            f"；💎高变换潜能(换「{mod_adv['source_stat_zh']}」->「{mod_adv['target_stat_zh']}」有效GS≈{mod_adv['post_mod_effective_gs']})"
            if mod_adv["high_mod_potential"]
            else ""
        )

        if k8_hit is not None:
            k_code, action, nscore, reason = (
                "K8",
                "跨界保底(K8单条极值)",
                nscore + 18.0,
                f"{k8_hit[1]}（当前+{enh}估算ES={es} / GS={gs}）",
            )
        elif bad_right:
            action, sl_type, reason = (
                "止损分解",
                "右三件固定主属",
                f"右三件固定主属({s_zh.get(mt) or catalog.stat_zh(mt)})"
                + ("，常规轨不推荐（仅走赌速轨）" if spd_ok else "，且无赌速价值，直接止损"),
            )
        elif conf_msg:
            action, sl_type, reason = (
                "止损分解",
                "套装主属强冲突",
                conf_msg + ("（已转入赌速轨评估）" if spd_ok else "，且无4速赌速价值，直接止损"),
            )
        elif flat_cnt >= 2:
            action, sl_type, reason = (
                "止损分解",
                "双固定值副词条",
                f"含{flat_cnt}条固定值副词条" + ("（仅走赌速轨）" if spd_ok else "且无赌速价值，直接止损"),
            )
        elif er_split:
            action, sl_type, reason = (
                "止损分解",
                "命抗双向分叉",
                f"+{enh} 命中({eff_raw}%,{eff_rolls}跳)与抗性({res_raw}%,{res_rolls}跳)双向均已跳点，词条严重分叉止损",
            )
        elif h0_fail:
            action, sl_type, reason = "止损分解", "紫装+0未达标", h0_fail
        elif h_mid_manual:
            manual_rev, action, reason = (
                True,
                ("人工复核(未知新套装保护)" if is_unk else "人工复核(稀缺套保护)"),
                h_mid_manual + mnote,
            )
        elif h_mid_yellow:
            action, reason = "观望/按需强化(黄灯)", h_mid_yellow + mnote
        elif h_mid_fail:
            action, sl_type, reason = "止损分解", f"紫装+{stage}未达标", h_mid_fail
        elif sf_manual:
            manual_rev, action, reason = (
                True,
                ("人工复核(未知新套装保护)" if is_unk else "人工复核(稀缺套保护)"),
                sf_manual + mnote,
            )
        elif sf_fail:
            action, sl_type, reason = "止损分解", "单固定值未达标", sf_fail
        elif epic0_uncoh:
            if is_unk or (is_scarce and es >= k_yellow):
                manual_rev, action, reason = (
                    True,
                    ("人工复核(未知新套装保护)" if is_unk else "人工复核(稀缺套保护)"),
                    (
                        f"+0红装无固定值但任意3条副词条不协同(四不像，估ES={es})，"
                        f"因属稀缺套({_set_zh(set_en)})降级人工复核"
                        f"{'；未知新套装，建议同步上游数据' if is_unk else ''}"
                    ),
                )
            else:
                action, sl_type, reason = (
                    "止损分解",
                    "四不像无协同",
                    f"+0红装无固定值但任意3条副词条不协同(四不像，估ES={es}，非赌速/非纯辅四件套)，直接止损",
                )
        elif epic_mid_uncoh:
            if is_unk or (is_scarce and es >= k_yellow):
                manual_rev, action, reason = (
                    True,
                    ("人工复核(未知新套装保护)" if is_unk else "人工复核(稀缺套保护)"),
                    (
                        f"+{stage}红装无赌速且无固值词条分裂(估ES={es})，"
                        f"因属稀缺套({_set_zh(set_en)})降级人工复核"
                        f"{'；未知新套装，建议同步上游数据' if is_unk else ''}"
                    ),
                )
            else:
                action, sl_type, reason = (
                    "止损分解",
                    "四不像无协同",
                    f"+{stage}红装无赌速且无固值词条分裂四不像(估ES={es})，直接止损",
                )
        elif es >= green_es:
            gn = (
                "；+0命抗纯辅/速度鞋保留观察"
                if _is_eff_res_pure_support_plus0(enh, gear, main_bit, mslot, sub_mask, b)
                else ""
            )
            if es >= green_es + 3.0 or synergy >= 0.72:
                action, reason = (
                    "优先强化",
                    (
                        f"{tier_prof} +{enh}估算ES={es}(≥绿线{green_es})，"
                        f"预计+15重铸ES≈{proj_ref_es}(GS≈{proj_ref_gs})，"
                        f"契合{arch_name}({int(synergy * 100)}%){gn}{mnote}"
                    ),
                )
            else:
                action, reason = (
                    "继续强化(+3/+6观察)",
                    f"{tier_prof} +{enh}估算ES={es}(≥绿线{green_es})，建议追下一跳观察词条方向{gn}{mnote}",
                )
        elif stage >= 3 and es >= yellow_es:
            if primary_k is not None:
                k_code, action, nscore, reason = (
                    primary_k[0],
                    f"跨界保底({primary_k[0]})",
                    nscore + 8.0,
                    f"{primary_k[1]}；当前+{enh}估算ES={es}(黄灯{yellow_es}..{round(green_es - 0.1, 1)}){mnote}",
                )
            else:
                action, reason = (
                    "观望/按需强化(黄灯)",
                    (
                        f"{tier_prof} +{enh}估算ES={es}(处于黄灯区{yellow_es}~{round(green_es - 0.1, 1)})，"
                        f"按库存按需强化，下一跳未达绿线即止损{mnote}"
                    ),
                )
        elif is_scarce and es >= round(yellow_es - scarce_grace, 1):
            if primary_k is not None:
                k_code, action, nscore, reason = (
                    primary_k[0],
                    f"跨界保底({primary_k[0]}·稀缺宽容)",
                    nscore + 8.0,
                    (
                        f"{primary_k[1]}；{tier_prof} +{enh}估算ES={es}距黄线{yellow_es}差≤{scarce_grace}分，"
                        f"稀缺套({_set_zh(set_en)})宽容命中跨界保底{mnote}"
                    ),
                )
            else:
                manual_rev, action, reason = (
                    True,
                    ("人工复核(未知新套装保护)" if is_unk else "人工复核(稀缺套保护)"),
                    (
                        f"{tier_prof} +{enh}估算ES={es}距黄线{yellow_es}差≤{scarce_grace}分，"
                        f"因属稀缺套({_set_zh(set_en)})降级人工复核防误杀{mnote}"
                    ),
                )
        else:
            action, sl_type, reason = (
                "止损分解",
                "低于ES止损线",
                f"{tier_prof} +{enh}估算ES={es}低于止损线{yellow_es}(绿线{green_es}，当前GS={gs})",
            )

        if is_unk and action == "止损分解" and not spd_ok:
            manual_rev, sl_type, action, reason = (
                True,
                None,
                "人工复核(未知新套装保护)",
                f"未知新套装({set_en})默认按稀缺套保护，绝不误杀；建议同步上游数据（原判：{reason}）",
            )
        if (manual_rev or action == "止损分解") and spd_ok:
            continue
        out_mod, ns_r = (_sanitize_mod(mod_adv, inplace=True) if action == "止损分解" else mod_adv), round(nscore, 1)
        extra: dict[str, Any] = {
            "action": action,
            "priority_score": ns_r,
            "remaining_rolls": steps_left,
            "es_threshold_green": green_es,
            "es_threshold_yellow": yellow_es,
            "projected_es_15": proj_es15,
            "projected_reforged_es": proj_ref_es,
            "projected_gs_15": proj_gs15,
            "projected_reforged_gs": proj_ref_gs,
            "archetype": arch_name,
            "synergy": synergy,
            "k_rule": k_code,
            "k_rules": [c for c, _ in k_hits] if k_hits else [],
            "reason": reason,
        }
        if sl_type:
            extra["stoploss_type"] = sl_type
        (manual_cands if manual_rev else (stoploss_cands if action == "止损分解" else normal_cands)).append(
            (
                (es, enh) if manual_rev else ((es, -enh) if action == "止损分解" else (ns_r, es, proj_ref_es)),
                p,
                item_id,
                set_tier,
                out_mod,
                extra,
            )
        )

    def _top(rows: list[Any], rev: bool) -> list[dict[str, Any]]:
        return [_brief(r[1], r[2], r[3], r[4], r[5]) for r in sorted(rows, key=lambda x: x[0], reverse=rev)[:top_n]]

    hd_info = herodata_status if herodata_status is not None else _inspect_herodata_stale(catalog, b)
    hd_warnings, unk_sets = list(hd_info.get("warnings") or []), list(profile.get("unknown_sets") or [])
    if unk_sets:
        hd_warnings.append(
            f"检测到未知新套装({', '.join(unk_sets)})，已默认按稀缺套保护防误杀，"
            "建议运行 python scripts/sync_upstream.py sync 同步上游数据。"
        )
    return {
        "summary": {
            "rules_source": b["source"],
            "rule_version": b["rule_version"],
            "game_baseline": b["game_baseline"],
            "last_verified": b["last_verified"],
            "score_unit": "ES(游戏内估算，重铸榜同时提供GS与Lv90重铸ES)",
            "total_items_scanned": scanned,
            "total_items_in_inventory": len(parsed),
            "esh1_lv78_corrected_count": esh1_cnt,
            "total_esh1_lv78_corrected_count": total_esh1,
            "locked_items_count": locked_cnt,
            "total_locked_items_count": total_locked,
            "enhance_normal_candidates": len(normal_cands),
            "enhance_manual_review_candidates": len(manual_cands),
            "enhance_stoploss_candidates": len(stoploss_cands),
            "enhance_speed_candidates": len(speed_cands),
            "reforgeable_lv85_plus15": len(reforge_cands),
            "reforge_filtered_low_gs": ref_low_es,
            "reforge_filtered_low_es": ref_low_es,
            "plus15_retire_candidates": len(retire_cands),
            "mod_candidates_count": len(mod_cands),
            "high_mod_potential_count": high_mod_cnt,
            "unknown_sets_detected": unk_sets,
            "herodata_stale": bool(hd_info.get("herodata_stale", False)),
            "herodata_warnings": hd_warnings,
            "account_profile": {k: v for k, v in profile.items() if not k.startswith("_")},
            "params": {
                "min_level": min_level,
                "min_enhance": min_enhance,
                "max_enhance": max_enhance,
                "target_gs_reforged": target_gs_reforged,
                "include_equipped": include_equipped,
            },
        },
        "enhance_normal_top": _top(normal_cands, True),
        "enhance_manual_review_top": _top(manual_cands, True),
        "enhance_speed_top": _top(speed_cands, True),
        "enhance_stoploss_top": _top(stoploss_cands, False),
        "reforge_top": _top(reforge_cands, True),
        "plus15_retire_top": _top(retire_cands, False),
        "mod_candidates_top": _top(mod_cands, True),
    }


_INITIAL_BUNDLE = _get_rules_bundle()
RULE_VERSION, GAME_BASELINE, LAST_VERIFIED = (
    _INITIAL_BUNDLE["rule_version"],
    _INITIAL_BUNDLE["game_baseline"],
    _INITIAL_BUNDLE["last_verified"],
)
HERODATA_STALE_DAYS: int = _INITIAL_BUNDLE["herodata_stale_days"]
LEVEL_ES_BONUS_ANCHORS: dict[int, tuple[float, float, float, float, float, float]] = dict(
    _INITIAL_BUNDLE["es_bonus_anchors"]
)
KNOWN_SETS, HIGH_VALUE_RELAXED_SETS, DPS_STRICT_SETS = (
    set(_INITIAL_BUNDLE["known_sets"]),
    set(_INITIAL_BUNDLE["relaxed_plus0_sets"]),
    set(_INITIAL_BUNDLE["pure_offense_sets"]),
)
COHESIVE_STAT_CLUSTERS, PURE_SUPPORT_QUARTET = (
    _INITIAL_BUNDLE["cohesive_clusters"],
    set(_INITIAL_BUNDLE["pure_support_quartet"]),
)
SCARCE_SET_MAX_COUNT, SCARCE_SLOT_MAX_COUNT = (
    _INITIAL_BUNDLE["scarce_set_total_cut"],
    _INITIAL_BUNDLE["scarce_slot_set_cut"],
)
ABUNDANT_SET_MIN_COUNT, SCARCE_YELLOW_ES_GRACE = (
    _INITIAL_BUNDLE["abundant_set_total_cut"],
    _INITIAL_BUNDLE["scarce_yellow_tolerance"],
)
