"""Chinese/English localization and Fribbels game data catalog loader."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Canonical Fribbels set ordering (matches com.fribbels.enums.Set index 0..23)
_SET_SPECS: tuple[tuple[str, int, str, str], ...] = (
    ("HealthSet", 2, "生命套", "生命 血套 health hp"),
    ("DefenseSet", 2, "防御套", "防御 防套 defense def"),
    ("AttackSet", 4, "攻击套", "攻击 攻套 attack atk"),
    ("SpeedSet", 4, "速度套", "速度 速套 speed spd"),
    ("CriticalSet", 2, "暴击套", "暴击 暴套 critical crit cr"),
    ("HitSet", 2, "命中套", "命中 效果命中 hit eff"),
    ("DestructionSet", 4, "毁灭套", "毁灭 爆伤 爆伤套 暴伤套 destruction destr"),
    ("LifestealSet", 4, "吸血套", "吸血 lifesteal ls"),
    ("CounterSet", 4, "反击套", "反击 counter"),
    ("ResistSet", 2, "抵抗套", "抵抗 抗性 抗性套 resist res"),
    ("UnitySet", 2, "夹攻套", "夹攻 夹击 夹击套 unity"),
    ("RageSet", 4, "愤怒套", "愤怒 rage"),
    ("ImmunitySet", 2, "免疫套", "免疫 immunity immu"),
    ("PenetrationSet", 2, "穿透套", "穿透 penetration pen"),
    ("RevengeSet", 4, "复仇套", "复仇 revenge"),
    ("InjurySet", 4, "伤口套", "伤口 伤痕 伤痕套 injury"),
    ("ProtectionSet", 4, "守护套", "守护 护盾 护盾套 protection prot"),
    ("TorrentSet", 2, "激流套", "激流 torrent"),
    ("ReversalSet", 4, "逆转套", "逆转 逆袭 逆袭套 reversal"),
    ("RiposteSet", 4, "反制套", "反制 反制套 还击 还击套 回击 回击套 riposte"),
    ("WarfareSet", 4, "开战套", "开战 先攻 先攻套 warfare opener"),
    ("PursuitSet", 2, "追击套", "追击 pursuit chase"),
    ("WeakeningSet", 4, "弱化套", "弱化 弱化套 削弱 削弱套 weakening"),
    ("FervorSet", 2, "全力套", "全力 全力套 狂热 狂热套 fervor"),
)

_GEAR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Weapon", "武器", "武器 刀 剑 weapon w"),
    ("Helmet", "头盔", "头盔 头 帽子 helmet helm h"),
    ("Armor", "盔甲", "盔甲 衣服 甲 护甲 armor chest a"),
    ("Necklace", "项链", "项链 链 颈链 necklace neck n"),
    ("Ring", "戒指", "戒指 戒 ring r"),
    ("Boots", "鞋子", "鞋子 鞋 靴子 boots boot b"),
)

_STAT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Attack", "固定攻击", "attack atk flatatk flatattack 固定攻击 小攻 白字攻击"),
    ("AttackPercent", "攻击%", "attackpercent atk% atkpercent 攻击% 大攻 攻击力% 攻击"),
    ("Defense", "固定防御", "defense def flatdef flatdefense 固定防御 小防"),
    ("DefensePercent", "防御%", "defensepercent def% defpercent 防御% 大防 防御力% 防御"),
    ("Health", "固定生命", "health hp flathp flathealth 固定生命 小生 小血"),
    ("HealthPercent", "生命%", "healthpercent hp% hppercent 生命% 大生 大血 生命力% 生命 血量"),
    ("Speed", "速度", "speed spd 速度 速"),
    (
        "CriticalHitChancePercent",
        "暴击率%",
        "criticalhitchancepercent critchance critrate cr cr% 暴击率 暴击率% 暴率 暴击",
    ),
    (
        "CriticalHitDamagePercent",
        "暴击伤害%",
        "criticalhitdamagepercent critdamage cd cd% cdmg 暴击伤害 暴击伤害% 爆伤 爆伤% 暴伤",
    ),
    ("EffectivenessPercent", "效果命中%", "effectivenesspercent effectiveness eff eff% 效果命中 效果命中% 命中"),
    (
        "EffectResistancePercent",
        "效果抵抗%",
        "effectresistancepercent effectresistance res res% efr 效果抵抗 效果抵抗% 抵抗 抗性",
    ),
)

_RANK_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Epic", "传说", "epic 传说 红 红装"),
    ("Heroic", "英雄", "heroic 英雄 紫 紫装"),
    ("Rare", "稀有", "rare 稀有 蓝 蓝装"),
    ("Good", "高级", "good 高级 绿"),
    ("Normal", "普通", "normal 普通 白"),
)

_ATTR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("fire", "火", "fire 火焰 火"),
    ("ice", "水", "ice 寒气 冰 水"),
    ("wind", "木", "wind 自然 木 风 earth"),
    ("light", "光", "light 光明 光"),
    ("dark", "暗", "dark 黑暗 暗"),
)

_ROLE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("knight", "骑士", "knight 骑士 坦克"),
    ("warrior", "战士", "warrior 战士"),
    ("assassin", "盗贼", "assassin 盗贼 刺客"),
    ("ranger", "射手", "ranger 射手"),
    ("mage", "魔导士", "mage 魔导士 法师"),
    ("manauser", "精灵师", "manauser soulweaver 精灵师 奶妈"),
)


def _expand_zh_aliases(specs: tuple[tuple[str, str, str], ...]) -> tuple[dict[str, str], dict[str, str]]:
    return (
        {k: zh for k, zh, _ in specs},
        {a: k for k, _, aliases in specs for a in aliases.split()},
    )


SETS_BY_INDEX: tuple[str, ...] = tuple(s[0] for s in _SET_SPECS)
SET_PIECES: dict[str, int] = {k: pcs for k, pcs, _, _ in _SET_SPECS}
SET_ZH: dict[str, str] = {k: zh for k, _, zh, _ in _SET_SPECS}
SET_ALIASES: dict[str, str] = {a: k for k, _, _, aliases in _SET_SPECS for a in aliases.split()}

GEAR_SLOTS: tuple[str, ...] = tuple(s[0] for s in _GEAR_SPECS)
GEAR_ZH, GEAR_ALIASES = _expand_zh_aliases(_GEAR_SPECS)
STAT_ZH, STAT_ALIASES = _expand_zh_aliases(_STAT_SPECS)
RANK_ZH, RANK_ALIASES = _expand_zh_aliases(_RANK_SPECS)
ATTRIBUTE_ZH, ATTRIBUTE_ALIASES = _expand_zh_aliases(_ATTR_SPECS)
ROLE_ZH, ROLE_ALIASES = _expand_zh_aliases(_ROLE_SPECS)

_NORM_RE = re.compile(r"[\s_\-'’·.]+")
_SKILL_EXTRAS = (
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
)


def _norm_key(text: str) -> str:
    return _NORM_RE.sub("", text.strip().lower())


def _default_skills() -> dict[str, Any]:
    return {s: {"hitTypes": ["normal"], "targets": 0, "rate": 0, "pow": 0, "options": []} for s in ("S1", "S2", "S3")}


def _normalize_hero_skills(hero_info: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    skills = hero_info.get("skills")
    if not isinstance(skills, dict):
        skills = _default_skills()
    out: dict[str, list[dict[str, Any]]] = {}
    for sk in ("S1", "S2", "S3"):
        sd = skills.get(sk) or {}
        options = [dict(opt) for opt in (sd.get("options") or [])]
        for ht in sd.get("hitTypes") or []:
            if not any(ht in str(opt.get("name", "")) for opt in options):
                opt: dict[str, Any] = {
                    "name": f"{sk} {ht}",
                    "rate": sd.get("rate", 0),
                    "pow": sd.get("pow", 0),
                    "targets": sd.get("targets", 0),
                }
                for extra in _SKILL_EXTRAS:
                    if sd.get(extra) is not None:
                        opt[extra] = sd[extra]
                options.append(opt)
        out[sk] = options or [{"name": f"{sk} n/a", "targets": 0, "rate": 0, "pow": 0}]
    return out


def _base_to_stat_obj(stats: dict[str, Any]) -> dict[str, Any]:
    def pct(v: Any) -> int:
        return 0 if v is None else int(round(float(v) * 100))

    return {
        "atk": int(stats.get("atk", 0) or 0),
        "hp": int(stats.get("hp", 0) or 0),
        "def": int(stats.get("def", 0) or 0),
        "cr": pct(stats.get("chc", 0)),
        "cd": pct(stats.get("chd", 0)),
        "eff": pct(stats.get("eff", 0)),
        "res": pct(stats.get("efr", 0)),
        "spd": int(stats.get("spd", 0) or 0),
        "dac": pct(stats.get("dac", 0)),
        "bonusStats": {
            "bonusMaxAtkPercent": stats.get("bonusMaxAtkPercent", 0) or 0,
            "bonusMaxDefPercent": stats.get("bonusMaxDefPercent", 0) or 0,
            "bonusMaxHpPercent": stats.get("bonusMaxHpPercent", 0) or 0,
            "overrideAtk": stats.get("overrideAtk", 0) or 0,
            "overrideHp": stats.get("overrideHp", 0) or 0,
            "overrideDef": stats.get("overrideDef", 0) or 0,
            "overrideAdditionalCr": pct(stats.get("overrideAdditionalCr", 0)),
            "overrideAdditionalCd": pct(stats.get("overrideAdditionalCd", 0)),
            "overrideAdditionalSpd": stats.get("overrideAdditionalSpd", 0) or 0,
            "overrideAdditionalEff": pct(stats.get("overrideAdditionalEff", 0)),
            "overrideAdditionalRes": pct(stats.get("overrideAdditionalRes", 0)),
        },
    }


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _resolve_from(table: dict[str, str], raw: str, label: str) -> str:
    if (val := table.get(_norm_key(raw))) is not None:
        return val
    raise ValueError(f"Unknown {label}: {raw!r}")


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
        self.zh_translations = _load_json_dict(self.data_dir / "locales" / "zh" / "translation.json")
        self.hero_data = _load_json_dict(self.data_dir / "cache" / "herodata.json")
        self.artifact_data = _load_json_dict(self.data_dir / "cache" / "artifactdata.json")

        for en_name, info in self.hero_data.items():
            zh_name = self.zh_translations.get(en_name, en_name)
            self._hero_en_to_zh[en_name] = zh_name
            self._hero_norm_to_en[_norm_key(en_name)] = en_name
            if zh_name and zh_name != en_name:
                self._hero_zh_to_en[zh_name] = en_name
                self._hero_norm_to_en[_norm_key(zh_name)] = en_name
            if hero_id := info.get("_id"):
                self._hero_norm_to_en[_norm_key(str(hero_id))] = en_name

        for set_en in SETS_BY_INDEX:
            for tok in (set_en, set_en.removesuffix("Set"), SET_ZH[set_en], SET_ZH[set_en].removesuffix("套")):
                self._set_norm[_norm_key(tok)] = set_en
        self._set_norm.update({_norm_key(a): t for a, t in SET_ALIASES.items()})

        for g in GEAR_SLOTS:
            self._gear_norm[_norm_key(g)] = self._gear_norm[_norm_key(GEAR_ZH[g])] = g
        self._gear_norm.update({_norm_key(a): t for a, t in GEAR_ALIASES.items()})

        for st, zh in STAT_ZH.items():
            self._stat_norm[_norm_key(st)] = self._stat_norm[_norm_key(zh)] = st
        self._stat_norm.update({_norm_key(a): t for a, t in STAT_ALIASES.items()})

    def hero_zh(self, en_name: str | None) -> str:
        return "" if not en_name else self._hero_en_to_zh.get(en_name, self.zh_translations.get(en_name, en_name))

    def artifact_zh(self, en_name: str | None) -> str:
        return "" if (not en_name or en_name == "None") else self.zh_translations.get(en_name, en_name)

    def set_zh(self, set_en: str) -> str:
        return SET_ZH.get(set_en, set_en)

    def gear_zh(self, gear_en: str) -> str:
        return GEAR_ZH.get(gear_en, gear_en)

    def stat_zh(self, stat_en: str) -> str:
        return STAT_ZH.get(stat_en, stat_en)

    def rank_zh(self, rank_en: str) -> str:
        return RANK_ZH.get(rank_en, rank_en)

    def attribute_zh(self, attr_en: str | None) -> str:
        return "" if not attr_en else ATTRIBUTE_ZH.get(attr_en.lower(), attr_en)

    def role_zh(self, role_en: str | None) -> str:
        return "" if not role_en else ROLE_ZH.get(role_en.lower(), role_en)

    def resolve_set(self, raw: str) -> str:
        return _resolve_from(self._set_norm, raw, "gear set")

    def resolve_gear(self, raw: str) -> str:
        return _resolve_from(self._gear_norm, raw, "gear slot")

    def resolve_stat(self, raw: str) -> str:
        return _resolve_from(self._stat_norm, raw, "stat type")

    def resolve_rank(self, raw: str) -> str:
        return _resolve_from(RANK_ALIASES, raw, "item rank")

    def resolve_attribute(self, raw: str) -> str:
        return _resolve_from(ATTRIBUTE_ALIASES, raw, "hero attribute")

    def resolve_role(self, raw: str) -> str:
        return _resolve_from(ROLE_ALIASES, raw, "hero role")

    def resolve_hero_name(self, query: str) -> str | None:
        q = query.strip()
        if not q:
            return None
        if q in self.hero_data:
            return q
        if hit := self._hero_norm_to_en.get(_norm_key(q)):
            return hit
        q_low = q.lower()
        matches = [
            (min(len(en), len(zh)), en) for en, zh in self._hero_en_to_zh.items() if q_low in en.lower() or q in zh
        ]
        return min(matches)[1] if matches else None

    def hero_matches_query(self, en_name: str, query: str) -> bool:
        q = query.strip()
        if not q:
            return True
        zh = self.hero_zh(en_name)
        if q.lower() in en_name.lower() or q in zh:
            return True
        qn = _norm_key(q)
        return qn == _norm_key(en_name) or qn == _norm_key(zh)

    def sets_array_to_names(self, sets_arr: list[int] | None) -> list[dict[str, str]]:
        if not sets_arr:
            return []
        active: list[dict[str, str]] = []
        for set_en, count in zip(SETS_BY_INDEX, sets_arr):
            if count:
                for _ in range(int(count) // SET_PIECES[set_en]):
                    active.append({"set": set_en, "set_zh": SET_ZH.get(set_en, set_en)})
        return active

    def build_base_stats_payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, info in self.hero_data.items():
            calc = info.get("calculatedStatus")
            if isinstance(calc, dict):
                out[name] = {
                    "lv50FiveStarFullyAwakened": _base_to_stat_obj(calc.get("lv50FiveStarFullyAwakened") or {}),
                    "lv60SixStarFullyAwakened": _base_to_stat_obj(calc.get("lv60SixStarFullyAwakened") or {}),
                    "skills": _normalize_hero_skills(info),
                }
        return {"baseStatsByName": out}

    def build_artifact_stats_payload(self) -> dict[str, Any]:
        fixed: dict[str, Any] = {}
        for name, info in self.artifact_data.items():
            stats = info.get("stats") or {}
            fixed[name] = {
                **info,
                "attack": stats.get("attack", 0),
                "health": stats.get("health", 0),
                "defense": stats.get("defense", 0),
            }
        return {"artifactStatsByName": fixed}

    def build_new_hero_template(self, en_name: str, *, hero_uuid: str, stars: int = 6) -> dict[str, Any] | None:
        info = self.hero_data.get(en_name)
        if not info:
            return None
        return {
            "id": hero_uuid,
            "name": en_name,
            "rarity": int(info.get("rarity", 5) or 5),
            "attribute": info.get("attribute", ""),
            "role": info.get("role", ""),
            "stars": int(stars or 6),
            "skills": _normalize_hero_skills(info),
            "equipment": {},
            "builds": [],
        }

    def get_artifact_stats(self, artifact_name: str | None, artifact_level: Any) -> dict[str, float]:
        info = self.artifact_data.get(artifact_name) if artifact_name and artifact_name != "None" else None
        if not info:
            return {"attack": 0.0, "health": 0.0, "defense": 0.0}
        try:
            lvl = max(0, min(int(artifact_level), 30))
        except (TypeError, ValueError):
            lvl = 0
        stats = info.get("stats") or {}
        factor = 1.0 + (lvl / 30.0) * 12.0 if lvl > 0 else 1.0
        return {k: float(stats.get(k, 0) or 0) * factor for k in ("attack", "health", "defense")}
