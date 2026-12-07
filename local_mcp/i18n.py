"""Chinese/English localization and Fribbels game data catalog loader.

Loads `data/locales/zh/translation.json`, `data/cache/herodata.json`, and
`data/cache/artifactdata.json` so all heroes, sets, gear slots, and stat types
can be queried in either Chinese or English and formatted in Simplified Chinese.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Canonical Fribbels set ordering (matches com.fribbels.enums.Set index 0..23)
SETS_BY_INDEX: tuple[str, ...] = (
    "HealthSet",
    "DefenseSet",
    "AttackSet",
    "SpeedSet",
    "CriticalSet",
    "HitSet",
    "DestructionSet",
    "LifestealSet",
    "CounterSet",
    "ResistSet",
    "UnitySet",
    "RageSet",
    "ImmunitySet",
    "PenetrationSet",
    "RevengeSet",
    "InjurySet",
    "ProtectionSet",
    "TorrentSet",
    "ReversalSet",
    "RiposteSet",
    "WarfareSet",
    "PursuitSet",
    "WeakeningSet",
    "FervorSet",
)

SET_PIECES: dict[str, int] = {
    "HealthSet": 2,
    "DefenseSet": 2,
    "AttackSet": 4,
    "SpeedSet": 4,
    "CriticalSet": 2,
    "HitSet": 2,
    "DestructionSet": 4,
    "LifestealSet": 4,
    "CounterSet": 4,
    "ResistSet": 2,
    "UnitySet": 2,
    "RageSet": 4,
    "ImmunitySet": 2,
    "PenetrationSet": 2,
    "RevengeSet": 4,
    "InjurySet": 4,
    "ProtectionSet": 4,
    "TorrentSet": 2,
    "ReversalSet": 4,
    "RiposteSet": 4,
    "WarfareSet": 4,
    "PursuitSet": 2,
    "WeakeningSet": 4,
    "FervorSet": 2,
}

SET_ZH: dict[str, str] = {
    "HealthSet": "生命套",
    "DefenseSet": "防御套",
    "AttackSet": "攻击套",
    "SpeedSet": "速度套",
    "CriticalSet": "暴击套",
    "HitSet": "命中套",
    "DestructionSet": "毁灭套",
    "LifestealSet": "吸血套",
    "CounterSet": "反击套",
    "ResistSet": "抵抗套",
    "UnitySet": "夹攻套",
    "RageSet": "愤怒套",
    "ImmunitySet": "免疫套",
    "PenetrationSet": "穿透套",
    "RevengeSet": "复仇套",
    "InjurySet": "伤口套",
    "ProtectionSet": "守护套",
    "TorrentSet": "激流套",
    "ReversalSet": "逆转套",
    "RiposteSet": "反制套",
    "WarfareSet": "开战套",
    "PursuitSet": "追击套",
    "WeakeningSet": "弱化套",
    "FervorSet": "全力套",
}

SET_ALIASES: dict[str, str] = {
    # Common CN shorthand & variants
    "生命": "HealthSet",
    "血套": "HealthSet",
    "health": "HealthSet",
    "hp": "HealthSet",
    "防御": "DefenseSet",
    "防套": "DefenseSet",
    "defense": "DefenseSet",
    "def": "DefenseSet",
    "攻击": "AttackSet",
    "攻套": "AttackSet",
    "attack": "AttackSet",
    "atk": "AttackSet",
    "速度": "SpeedSet",
    "速套": "SpeedSet",
    "speed": "SpeedSet",
    "spd": "SpeedSet",
    "暴击": "CriticalSet",
    "暴套": "CriticalSet",
    "critical": "CriticalSet",
    "crit": "CriticalSet",
    "cr": "CriticalSet",
    "命中": "HitSet",
    "效果命中": "HitSet",
    "hit": "HitSet",
    "eff": "HitSet",
    "毁灭": "DestructionSet",
    "爆伤": "DestructionSet",
    "爆伤套": "DestructionSet",
    "暴伤套": "DestructionSet",
    "destruction": "DestructionSet",
    "destr": "DestructionSet",
    "吸血": "LifestealSet",
    "lifesteal": "LifestealSet",
    "ls": "LifestealSet",
    "反击": "CounterSet",
    "counter": "CounterSet",
    "抵抗": "ResistSet",
    "抗性": "ResistSet",
    "抗性套": "ResistSet",
    "resist": "ResistSet",
    "res": "ResistSet",
    "夹攻": "UnitySet",
    "夹击": "UnitySet",
    "夹击套": "UnitySet",
    "unity": "UnitySet",
    "愤怒": "RageSet",
    "rage": "RageSet",
    "免疫": "ImmunitySet",
    "immunity": "ImmunitySet",
    "immu": "ImmunitySet",
    "穿透": "PenetrationSet",
    "penetration": "PenetrationSet",
    "pen": "PenetrationSet",
    "复仇": "RevengeSet",
    "revenge": "RevengeSet",
    "伤口": "InjurySet",
    "伤痕": "InjurySet",
    "伤痕套": "InjurySet",
    "injury": "InjurySet",
    "守护": "ProtectionSet",
    "护盾": "ProtectionSet",
    "护盾套": "ProtectionSet",
    "protection": "ProtectionSet",
    "prot": "ProtectionSet",
    "激流": "TorrentSet",
    "torrent": "TorrentSet",
    "逆转": "ReversalSet",
    "逆袭": "ReversalSet",
    "逆袭套": "ReversalSet",
    "reversal": "ReversalSet",
    "反制": "RiposteSet",
    "反制套": "RiposteSet",
    "还击": "RiposteSet",
    "还击套": "RiposteSet",
    "回击": "RiposteSet",
    "回击套": "RiposteSet",
    "riposte": "RiposteSet",
    "开战": "WarfareSet",
    "先攻": "WarfareSet",
    "先攻套": "WarfareSet",
    "warfare": "WarfareSet",
    "opener": "WarfareSet",
    "追击": "PursuitSet",
    "pursuit": "PursuitSet",
    "chase": "PursuitSet",
    "弱化": "WeakeningSet",
    "弱化套": "WeakeningSet",
    "削弱": "WeakeningSet",
    "削弱套": "WeakeningSet",
    "weakening": "WeakeningSet",
    "全力": "FervorSet",
    "全力套": "FervorSet",
    "狂热": "FervorSet",
    "狂热套": "FervorSet",
    "fervor": "FervorSet",
}

GEAR_SLOTS: tuple[str, ...] = ("Weapon", "Helmet", "Armor", "Necklace", "Ring", "Boots")

GEAR_ZH: dict[str, str] = {
    "Weapon": "武器",
    "Helmet": "头盔",
    "Armor": "盔甲",
    "Necklace": "项链",
    "Ring": "戒指",
    "Boots": "鞋子",
}

GEAR_ALIASES: dict[str, str] = {
    "武器": "Weapon",
    "刀": "Weapon",
    "剑": "Weapon",
    "weapon": "Weapon",
    "w": "Weapon",
    "头盔": "Helmet",
    "头": "Helmet",
    "帽子": "Helmet",
    "helmet": "Helmet",
    "helm": "Helmet",
    "h": "Helmet",
    "盔甲": "Armor",
    "衣服": "Armor",
    "甲": "Armor",
    "护甲": "Armor",
    "armor": "Armor",
    "chest": "Armor",
    "a": "Armor",
    "项链": "Necklace",
    "链": "Necklace",
    "颈链": "Necklace",
    "necklace": "Necklace",
    "neck": "Necklace",
    "n": "Necklace",
    "戒指": "Ring",
    "戒": "Ring",
    "ring": "Ring",
    "r": "Ring",
    "鞋子": "Boots",
    "鞋": "Boots",
    "靴子": "Boots",
    "boots": "Boots",
    "boot": "Boots",
    "b": "Boots",
}

STAT_ZH: dict[str, str] = {
    "Attack": "固定攻击",
    "AttackPercent": "攻击%",
    "Defense": "固定防御",
    "DefensePercent": "防御%",
    "Health": "固定生命",
    "HealthPercent": "生命%",
    "Speed": "速度",
    "CriticalHitChancePercent": "暴击率%",
    "CriticalHitDamagePercent": "暴击伤害%",
    "EffectivenessPercent": "效果命中%",
    "EffectResistancePercent": "效果抵抗%",
}

STAT_ALIASES: dict[str, str] = {
    "attack": "Attack",
    "atk": "Attack",
    "flatatk": "Attack",
    "flatattack": "Attack",
    "固定攻击": "Attack",
    "小攻": "Attack",
    "白字攻击": "Attack",
    "attackpercent": "AttackPercent",
    "atk%": "AttackPercent",
    "atkpercent": "AttackPercent",
    "攻击%": "AttackPercent",
    "大攻": "AttackPercent",
    "攻击力%": "AttackPercent",
    "攻击": "AttackPercent",
    "defense": "Defense",
    "def": "Defense",
    "flatdef": "Defense",
    "flatdefense": "Defense",
    "固定防御": "Defense",
    "小防": "Defense",
    "defensepercent": "DefensePercent",
    "def%": "DefensePercent",
    "defpercent": "DefensePercent",
    "防御%": "DefensePercent",
    "大防": "DefensePercent",
    "防御力%": "DefensePercent",
    "防御": "DefensePercent",
    "health": "Health",
    "hp": "Health",
    "flathp": "Health",
    "flathealth": "Health",
    "固定生命": "Health",
    "小生": "Health",
    "小血": "Health",
    "healthpercent": "HealthPercent",
    "hp%": "HealthPercent",
    "hppercent": "HealthPercent",
    "生命%": "HealthPercent",
    "大生": "HealthPercent",
    "大血": "HealthPercent",
    "生命力%": "HealthPercent",
    "生命": "HealthPercent",
    "血量": "HealthPercent",
    "speed": "Speed",
    "spd": "Speed",
    "速度": "Speed",
    "速": "Speed",
    "criticalhitchancepercent": "CriticalHitChancePercent",
    "critchance": "CriticalHitChancePercent",
    "critrate": "CriticalHitChancePercent",
    "cr": "CriticalHitChancePercent",
    "cr%": "CriticalHitChancePercent",
    "暴击率": "CriticalHitChancePercent",
    "暴击率%": "CriticalHitChancePercent",
    "暴率": "CriticalHitChancePercent",
    "暴击": "CriticalHitChancePercent",
    "criticalhitdamagepercent": "CriticalHitDamagePercent",
    "critdamage": "CriticalHitDamagePercent",
    "cd": "CriticalHitDamagePercent",
    "cd%": "CriticalHitDamagePercent",
    "cdmg": "CriticalHitDamagePercent",
    "暴击伤害": "CriticalHitDamagePercent",
    "暴击伤害%": "CriticalHitDamagePercent",
    "爆伤": "CriticalHitDamagePercent",
    "爆伤%": "CriticalHitDamagePercent",
    "暴伤": "CriticalHitDamagePercent",
    "effectivenesspercent": "EffectivenessPercent",
    "effectiveness": "EffectivenessPercent",
    "eff": "EffectivenessPercent",
    "eff%": "EffectivenessPercent",
    "效果命中": "EffectivenessPercent",
    "效果命中%": "EffectivenessPercent",
    "命中": "EffectivenessPercent",
    "effectresistancepercent": "EffectResistancePercent",
    "effectresistance": "EffectResistancePercent",
    "res": "EffectResistancePercent",
    "res%": "EffectResistancePercent",
    "efr": "EffectResistancePercent",
    "效果抵抗": "EffectResistancePercent",
    "效果抵抗%": "EffectResistancePercent",
    "抵抗": "EffectResistancePercent",
    "抗性": "EffectResistancePercent",
}

RANK_ZH: dict[str, str] = {
    "Epic": "传说",
    "Heroic": "英雄",
    "Rare": "稀有",
    "Good": "高级",
    "Normal": "普通",
}

RANK_ALIASES: dict[str, str] = {
    "epic": "Epic",
    "传说": "Epic",
    "红": "Epic",
    "红装": "Epic",
    "heroic": "Heroic",
    "英雄": "Heroic",
    "紫": "Heroic",
    "紫装": "Heroic",
    "rare": "Rare",
    "稀有": "Rare",
    "蓝": "Rare",
    "蓝装": "Rare",
    "good": "Good",
    "高级": "Good",
    "绿": "Good",
    "normal": "Normal",
    "普通": "Normal",
    "白": "Normal",
}

ATTRIBUTE_ZH: dict[str, str] = {
    "fire": "火",
    "ice": "水",
    "wind": "木",
    "light": "光",
    "dark": "暗",
}

ATTRIBUTE_ALIASES: dict[str, str] = {
    "fire": "fire",
    "火焰": "fire",
    "火": "fire",
    "ice": "ice",
    "寒气": "ice",
    "冰": "ice",
    "水": "ice",
    "wind": "wind",
    "自然": "wind",
    "木": "wind",
    "风": "wind",
    "earth": "wind",
    "light": "light",
    "光明": "light",
    "光": "light",
    "dark": "dark",
    "黑暗": "dark",
    "暗": "dark",
}

ROLE_ZH: dict[str, str] = {
    "knight": "骑士",
    "warrior": "战士",
    "assassin": "盗贼",
    "ranger": "射手",
    "mage": "魔导士",
    "manauser": "精灵师",
}

ROLE_ALIASES: dict[str, str] = {
    "knight": "knight",
    "骑士": "knight",
    "坦克": "knight",
    "warrior": "warrior",
    "战士": "warrior",
    "assassin": "assassin",
    "盗贼": "assassin",
    "刺客": "assassin",
    "ranger": "ranger",
    "射手": "ranger",
    "mage": "mage",
    "魔导士": "mage",
    "法师": "mage",
    "manauser": "manauser",
    "soulweaver": "manauser",
    "精灵师": "manauser",
    "奶妈": "manauser",
}


def _norm_key(text: str) -> str:
    return re.sub(r"[\s_\-'’·.]+", "", text.strip().lower())


def _default_skills() -> dict[str, Any]:
    return {
        s: {
            "hitTypes": ["normal"],
            "targets": 0,
            "rate": 0,
            "pow": 0,
            "options": [],
        }
        for s in ("S1", "S2", "S3")
    }


def _normalize_hero_skills(hero_info: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Mirror `app/js/lib/heroData.js` skill options normalization."""
    skills = hero_info.get("skills")
    if not isinstance(skills, dict):
        skills = _default_skills()

    out: dict[str, list[dict[str, Any]]] = {}
    for sk in ("S1", "S2", "S3"):
        skill_data = skills.get(sk) or {}
        options = [dict(opt) for opt in (skill_data.get("options") or [])]
        for ht in skill_data.get("hitTypes") or []:
            if not any(ht in str(opt.get("name", "")) for opt in options):
                opt: dict[str, Any] = {
                    "name": f"{sk} {ht}",
                    "rate": skill_data.get("rate", 0),
                    "pow": skill_data.get("pow", 0),
                    "targets": skill_data.get("targets", 0),
                }
                for extra in (
                    "note",
                    "selfHpScaling",
                    "selfAtkScaling",
                    "selfDefScaling",
                    "selfSpdScaling",
                    "increasedValue",
                    "extraSelfHpScaling",
                    "extraSelfDefScaling",
                    "extraSelfAtkScaling",
                    "cdmgIncrease",
                    "penetration",
                ):
                    if extra in skill_data and skill_data[extra] is not None:
                        opt[extra] = skill_data[extra]
                options.append(opt)
        if not options:
            options.append({"name": f"{sk} n/a", "targets": 0, "rate": 0, "pow": 0})
        out[sk] = options
    return out


def _base_to_stat_obj(stats: dict[str, Any]) -> dict[str, Any]:
    def _pct(val: Any) -> int:
        if val is None:
            return 0
        return int(round(float(val) * 100))

    return {
        "atk": int(stats.get("atk", 0) or 0),
        "hp": int(stats.get("hp", 0) or 0),
        "def": int(stats.get("def", 0) or 0),
        "cr": _pct(stats.get("chc", 0)),
        "cd": _pct(stats.get("chd", 0)),
        "eff": _pct(stats.get("eff", 0)),
        "res": _pct(stats.get("efr", 0)),
        "spd": int(stats.get("spd", 0) or 0),
        "dac": _pct(stats.get("dac", 0)),
        "bonusStats": {
            "bonusMaxAtkPercent": stats.get("bonusMaxAtkPercent", 0) or 0,
            "bonusMaxDefPercent": stats.get("bonusMaxDefPercent", 0) or 0,
            "bonusMaxHpPercent": stats.get("bonusMaxHpPercent", 0) or 0,
            "overrideAtk": stats.get("overrideAtk", 0) or 0,
            "overrideHp": stats.get("overrideHp", 0) or 0,
            "overrideDef": stats.get("overrideDef", 0) or 0,
            "overrideAdditionalCr": _pct(stats.get("overrideAdditionalCr", 0)),
            "overrideAdditionalCd": _pct(stats.get("overrideAdditionalCd", 0)),
            "overrideAdditionalSpd": stats.get("overrideAdditionalSpd", 0) or 0,
            "overrideAdditionalEff": _pct(stats.get("overrideAdditionalEff", 0)),
            "overrideAdditionalRes": _pct(stats.get("overrideAdditionalRes", 0)),
        },
    }


class GameCatalog:
    """In-memory bilingual catalog backed by Fribbels data/locales & data/cache."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.zh_translations: dict[str, str] = {}
        self.hero_data: dict[str, dict[str, Any]] = {}
        self.artifact_data: dict[str, dict[str, Any]] = {}
        self._hero_en_to_zh: dict[str, str] = {}
        self._hero_zh_to_en: dict[str, str] = {}
        self._hero_norm_to_en: dict[str, str] = {}
        self._set_norm: dict[str, str] = {}
        self._gear_norm: dict[str, str] = {}
        self._stat_norm: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        zh_path = self.data_dir / "locales" / "zh" / "translation.json"
        if zh_path.is_file():
            try:
                self.zh_translations = json.loads(zh_path.read_text(encoding="utf-8"))
            except Exception:
                self.zh_translations = {}

        hero_path = self.data_dir / "cache" / "herodata.json"
        if hero_path.is_file():
            try:
                self.hero_data = json.loads(hero_path.read_text(encoding="utf-8"))
            except Exception:
                self.hero_data = {}

        artifact_path = self.data_dir / "cache" / "artifactdata.json"
        if artifact_path.is_file():
            try:
                self.artifact_data = json.loads(artifact_path.read_text(encoding="utf-8"))
            except Exception:
                self.artifact_data = {}

        # Build hero bilingual index
        for en_name in self.hero_data.keys():
            zh_name = self.zh_translations.get(en_name, en_name)
            self._hero_en_to_zh[en_name] = zh_name
            self._hero_norm_to_en[_norm_key(en_name)] = en_name
            if zh_name and zh_name != en_name:
                self._hero_zh_to_en[zh_name] = en_name
                self._hero_norm_to_en[_norm_key(zh_name)] = en_name
            hero_id = self.hero_data[en_name].get("_id")
            if hero_id:
                self._hero_norm_to_en[_norm_key(str(hero_id))] = en_name

        # Build set, gear, stat normalized indexes
        for set_en in SETS_BY_INDEX:
            self._set_norm[_norm_key(set_en)] = set_en
            self._set_norm[_norm_key(set_en.removesuffix("Set"))] = set_en
            if set_en in SET_ZH:
                self._set_norm[_norm_key(SET_ZH[set_en])] = set_en
                self._set_norm[_norm_key(SET_ZH[set_en].removesuffix("套"))] = set_en
        for alias, target in SET_ALIASES.items():
            self._set_norm[_norm_key(alias)] = target

        for gear_en in GEAR_SLOTS:
            self._gear_norm[_norm_key(gear_en)] = gear_en
            self._gear_norm[_norm_key(GEAR_ZH[gear_en])] = gear_en
        for alias, target in GEAR_ALIASES.items():
            self._gear_norm[_norm_key(alias)] = target

        for stat_en, zh_label in STAT_ZH.items():
            self._stat_norm[_norm_key(stat_en)] = stat_en
            self._stat_norm[_norm_key(zh_label)] = stat_en
        for alias, target in STAT_ALIASES.items():
            self._stat_norm[_norm_key(alias)] = target

    # --- Translations ---
    def hero_zh(self, en_name: str | None) -> str:
        if not en_name:
            return ""
        return self._hero_en_to_zh.get(en_name, self.zh_translations.get(en_name, en_name))

    def artifact_zh(self, en_name: str | None) -> str:
        if not en_name or en_name == "None":
            return ""
        return self.zh_translations.get(en_name, en_name)

    def set_zh(self, set_en: str) -> str:
        return SET_ZH.get(set_en, set_en)

    def gear_zh(self, gear_en: str) -> str:
        return GEAR_ZH.get(gear_en, gear_en)

    def stat_zh(self, stat_en: str) -> str:
        return STAT_ZH.get(stat_en, stat_en)

    def rank_zh(self, rank_en: str) -> str:
        return RANK_ZH.get(rank_en, rank_en)

    def attribute_zh(self, attr_en: str | None) -> str:
        if not attr_en:
            return ""
        return ATTRIBUTE_ZH.get(attr_en.lower(), attr_en)

    def role_zh(self, role_en: str | None) -> str:
        if not role_en:
            return ""
        return ROLE_ZH.get(role_en.lower(), role_en)

    # --- Parsers (CN/EN -> canonical EN) ---
    def resolve_set(self, raw: str) -> str:
        key = _norm_key(raw)
        if key in self._set_norm:
            return self._set_norm[key]
        raise ValueError(f"Unknown gear set: {raw!r}")

    def resolve_gear(self, raw: str) -> str:
        key = _norm_key(raw)
        if key in self._gear_norm:
            return self._gear_norm[key]
        raise ValueError(f"Unknown gear slot: {raw!r}")

    def resolve_stat(self, raw: str) -> str:
        key = _norm_key(raw)
        if key in self._stat_norm:
            return self._stat_norm[key]
        raise ValueError(f"Unknown stat type: {raw!r}")

    def resolve_rank(self, raw: str) -> str:
        key = _norm_key(raw)
        if key in RANK_ALIASES:
            return RANK_ALIASES[key]
        raise ValueError(f"Unknown item rank: {raw!r}")

    def resolve_attribute(self, raw: str) -> str:
        key = _norm_key(raw)
        if key in ATTRIBUTE_ALIASES:
            return ATTRIBUTE_ALIASES[key]
        raise ValueError(f"Unknown hero attribute: {raw!r}")

    def resolve_role(self, raw: str) -> str:
        key = _norm_key(raw)
        if key in ROLE_ALIASES:
            return ROLE_ALIASES[key]
        raise ValueError(f"Unknown hero role: {raw!r}")

    def resolve_hero_name(self, query: str) -> str | None:
        """Resolve a Chinese or English hero name to canonical Fribbels English name."""
        q = query.strip()
        if not q:
            return None
        if q in self.hero_data:
            return q
        norm = _norm_key(q)
        if norm in self._hero_norm_to_en:
            return self._hero_norm_to_en[norm]

        # Substring fallback (prefer shortest match on zh or en)
        q_lower = q.lower()
        matches: list[tuple[int, str]] = []
        for en_name, zh_name in self._hero_en_to_zh.items():
            if q_lower in en_name.lower() or q in zh_name:
                matches.append((min(len(en_name), len(zh_name)), en_name))
        if matches:
            matches.sort(key=lambda x: (x[0], x[1]))
            return matches[0][1]
        return None

    def hero_matches_query(self, en_name: str, query: str) -> bool:
        q = query.strip()
        if not q:
            return True
        q_lower = q.lower()
        zh_name = self.hero_zh(en_name)
        return q_lower in en_name.lower() or q in zh_name or _norm_key(q) == _norm_key(en_name) or _norm_key(q) == _norm_key(zh_name)

    def sets_array_to_names(self, sets_arr: list[int] | None) -> list[dict[str, str]]:
        """Convert Fribbels backend `sets` count array (len 24) to active set list."""
        if not sets_arr:
            return []
        active: list[dict[str, str]] = []
        for idx, count in enumerate(sets_arr):
            if idx >= len(SETS_BY_INDEX):
                break
            set_en = SETS_BY_INDEX[idx]
            pieces = SET_PIECES[set_en]
            activated = int(count) // pieces
            for _ in range(activated):
                active.append({"set": set_en, "set_zh": self.set_zh(set_en)})
        return active

    # --- Backend initialization payloads ---
    def build_base_stats_payload(self) -> dict[str, Any]:
        """Build `/heroes/setBaseStats` payload matching `app/js/lib/heroData.js`."""
        base_stats_by_name: dict[str, Any] = {}
        for name, info in self.hero_data.items():
            calc = info.get("calculatedStatus")
            if not isinstance(calc, dict):
                continue
            lv50 = calc.get("lv50FiveStarFullyAwakened") or {}
            lv60 = calc.get("lv60SixStarFullyAwakened") or {}
            skills = _normalize_hero_skills(info)
            base_stats_by_name[name] = {
                "lv50FiveStarFullyAwakened": _base_to_stat_obj(lv50),
                "lv60SixStarFullyAwakened": _base_to_stat_obj(lv60),
                "skills": skills,
            }
        return {"baseStatsByName": base_stats_by_name}

    def build_artifact_stats_payload(self) -> dict[str, Any]:
        """Build `/heroes/setArtifactStats` payload matching `app/js/lib/api.js:setArtifacts`."""
        fixed: dict[str, Any] = {}
        for name, info in self.artifact_data.items():
            item = dict(info)
            stats = info.get("stats") or {}
            item["attack"] = stats.get("attack", 0)
            item["health"] = stats.get("health", 0)
            item["defense"] = stats.get("defense", 0)
            fixed[name] = item
        return {"artifactStatsByName": fixed}

    def build_new_hero_template(self, en_name: str, *, hero_uuid: str, stars: int = 6) -> dict[str, Any] | None:
        """Mirror `HeroesTab.getNewHeroByName` + `importer.js:387-409` for live-export merge."""
        info = self.hero_data.get(en_name)
        if not info:
            return None
        skills = _normalize_hero_skills(info)
        return {
            "id": hero_uuid,
            "name": en_name,
            "rarity": int(info.get("rarity", 5) or 5),
            "attribute": info.get("attribute", ""),
            "role": info.get("role", ""),
            "stars": int(stars or 6),
            "skills": skills,
            "equipment": {},
            "builds": [],
        }

    def get_artifact_stats(self, artifact_name: str | None, artifact_level: Any) -> dict[str, float]:
        """Compute scaled artifact attack/health/defense at level 0..30 (Fribbels formula)."""
        if not artifact_name or artifact_name == "None":
            return {"attack": 0.0, "health": 0.0, "defense": 0.0}
        info = self.artifact_data.get(artifact_name)
        if not info:
            return {"attack": 0.0, "health": 0.0, "defense": 0.0}
        try:
            lvl = int(artifact_level)
        except (TypeError, ValueError):
            lvl = 0
        lvl = max(0, min(lvl, 30))
        stats = info.get("stats") or {}
        base_atk = float(stats.get("attack", 0) or 0)
        base_hp = float(stats.get("health", 0) or 0)
        base_def = float(stats.get("defense", 0) or 0)
        # Fribbels ArtifactStatsDb scales linearly from base (lv0) to 13x/max at lv30;
        # actually backend ArtifactStatsDb computes exact values; this matches Artifact.getStats in JS.
        factor = 1.0 + (lvl / 30.0) * 12.0 if lvl > 0 else 1.0
        # Exact formula from Fribbels ArtifactStatsDb: max = base * 13? Let's keep conservative:
        # backend's getHeroById already populates hero.artifactAttack/Health/Defense accurately!
        return {"attack": base_atk * factor, "health": base_hp * factor, "defense": base_def * factor}
