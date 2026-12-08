"""High-level Fribbels local control service backing both MCP server and CLI."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import shutil
import tempfile
import uuid
from operator import itemgetter
from pathlib import Path
from typing import Any

from local_mcp.augmenter import (
    apply_priority_filter,
    apply_substat_mods,
    augment_items,
    build_merge_heroes,
    is_live_export_payload,
    is_reforgeable_now,
)
from local_mcp.backend import BackendError, FribbelsBackendClient
from local_mcp.config import RuntimeConfig
from local_mcp.evaluator import HERODATA_STALE_DAYS, evaluate_enhance_and_reforge, get_herodata_stale_days, is_locked  # noqa: F401
from local_mcp.i18n import GEAR_SLOTS, SET_PIECES, GameCatalog

VALID_SORT_COLUMNS = {
    "atk",
    "hp",
    "def",
    "spd",
    "cr",
    "cd",
    "eff",
    "res",
    "dac",
    "cp",
    "hpps",
    "ehp",
    "ehpps",
    "dmg",
    "dmgps",
    "mcdmg",
    "mcdmgps",
    "dmgh",
    "dmgd",
    "s1",
    "s2",
    "s3",
    "upgrades",
    "conversions",
    "eq",
    "score",
    "bs",
    "priority",
}
STAT_DELTA_KEYS = ("atk", "hp", "def", "spd", "cr", "cd", "eff", "res", "ehp", "cp", "dmg", "mcdmg", "score", "bs")
_HERO_STAT_SORT_KEYS = set(STAT_DELTA_KEYS)
_LIMIT_FIELD_MAP: dict[str, str] = {
    **{
        f"{k}_{b}": f"input{k.capitalize()}{b.capitalize()}Limit"
        for k in ("atk", "hp", "def", "spd", "cr", "cd", "eff", "res")
        for b in ("min", "max")
    },
    **{
        f"{k}_{b}": f"input{b.capitalize()}{tag}Limit"
        for k, tag in (
            ("cp", "Cp"),
            ("ehp", "Ehp"),
            ("hpps", "Hpps"),
            ("ehpps", "Ehpps"),
            ("dmg", "Dmg"),
            ("dmgps", "Dmgps"),
            ("mcdmg", "Mcdmg"),
            ("mcdmgps", "Mcdmgps"),
            ("dmgh", "DmgH"),
            ("dmgd", "DmgD"),
            ("score", "Score"),
            ("gs", "Score"),
            ("bs", "BS"),
            ("upgrades", "Upgrades"),
            ("conversions", "Conversions"),
            ("eq", "Equipped"),
        )
        for b in ("min", "max")
    },
}
_LIMIT_FIELD_VALUES = set(_LIMIT_FIELD_MAP.values())


def _utc_stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _extract_stats(obj: dict[str, Any]) -> dict[str, int]:
    return {k: int(obj.get(k) or 0) for k in STAT_DELTA_KEYS}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_save_json(path_str: str, label: str = "Save") -> tuple[Path, dict[str, Any]]:
    p = Path(path_str).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"{label} file not found: {p}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "items" not in raw:
        raise ValueError(f"Invalid {label.lower()} JSON (missing 'items'): {p}")
    return p, raw


def verify_global_zero_conflicts(heroes: list[dict[str, Any]], items: list[dict[str, Any]]) -> dict[str, Any]:
    owner_by_item: dict[str, list[dict[str, str]]] = {}
    for hero in heroes:
        hid, hname, equip = str(hero.get("id") or ""), str(hero.get("name") or ""), hero.get("equipment")
        if isinstance(equip, dict):
            for slot, it in equip.items():
                if isinstance(it, dict) and it.get("id"):
                    owner_by_item.setdefault(str(it["id"]), []).append(
                        {"hero_id": hid, "hero_name": hname, "slot": str(slot)}
                    )
    duplicates = {iid: owners for iid, owners in owner_by_item.items() if len(owners) > 1}
    mismatches = [
        {"item_id": iid, "item_equippedById": eq_by or None, "hero_owners": owners}
        for it in items
        for iid, eq_by, owners in (
            (str(it.get("id") or ""), it.get("equippedById"), owner_by_item.get(str(it.get("id") or ""), [])),
        )
        if (eq_by and not any(o["hero_id"] == eq_by for o in owners)) or (not eq_by and owners)
    ]
    return {
        "ok": not duplicates and not mismatches,
        "duplicate_count": len(duplicates),
        "duplicates": duplicates,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:20],
    }


def _compute_set_groups_and_format(
    sets: list[Any] | None,
    sets_one: list[str] | None,
    sets_two: list[str] | None,
    sets_three: list[str] | None,
    catalog: GameCatalog,
) -> tuple[list[str], list[str], list[str], int]:
    if sets_one is not None or sets_two is not None or sets_three is not None:
        s1, s2, s3 = ([catalog.resolve_set(x) for x in (g or [])] for g in (sets_one, sets_two, sets_three))
    elif sets:
        if all(isinstance(x, str) for x in sets):
            resolved = [catalog.resolve_set(x) for x in sets]
            four_pcs, two_pcs = [s for s in resolved if SET_PIECES[s] == 4], [s for s in resolved if SET_PIECES[s] == 2]
            if len(four_pcs) > 1:
                raise ValueError(
                    f"Cannot require multiple 4-piece sets simultaneously: {four_pcs}. Use nested list for OR."
                )
            if four_pcs:
                if len(two_pcs) > 1:
                    raise ValueError(
                        "With a 4-piece set, at most one 2-piece slot can be required (use nested list for OR)."
                    )
                s1, s2, s3 = four_pcs, two_pcs, []
            else:
                if len(two_pcs) > 3:
                    raise ValueError("At most 3 two-piece sets can be required simultaneously.")
                s1, s2, s3 = ([two_pcs[i]] if len(two_pcs) > i else [] for i in range(3))
        else:
            groups: list[list[str]] = []
            for entry in sets:
                if isinstance(entry, str):
                    groups.append([catalog.resolve_set(entry)])
                elif isinstance(entry, list):
                    groups.append([catalog.resolve_set(str(x)) for x in entry])
                else:
                    raise ValueError(f"Invalid set specification: {entry!r}")
            if len(groups) > 3:
                raise ValueError("At most 3 set filter groups are supported.")
            s1, s2, s3 = (groups[i] if i < len(groups) else [] for i in range(3))
    else:
        s1, s2, s3 = [], [], []

    def has_p(lst: list[str], p: int) -> bool:
        return any(SET_PIECES[s] == p for s in lst)

    if not s1:
        if s2 or s3:
            raise ValueError("Invalid sets: fill set slots from first to last.")
        return [], [], [], 0
    if has_p(s1, 4):
        if has_p(s1, 2):
            raise ValueError("Invalid sets: first set group must be all 4-piece or all 2-piece sets.")
        if has_p(s2, 4) or s3:
            raise ValueError("Invalid sets: with a 4-piece first set, only the second slot may hold 2-piece sets.")
        return s1, s2, [], (1 if s2 else 2)
    if has_p(s2, 4) or has_p(s3, 4):
        raise ValueError("Invalid sets: 4-piece sets must be placed in the first set group.")
    if s2 and s3:
        return s1, s2, s3, 5
    if s2:
        return s1, s2, [], 4
    if s3:
        raise ValueError("Invalid sets: fill set slots from first to last.")
    return s1, [], [], 3


class FribbelsService:
    """Facade exposing all 9 Fribbels local control tools."""

    def __init__(
        self,
        config: RuntimeConfig | None = None,
        *,
        catalog: GameCatalog | None = None,
        backend: FribbelsBackendClient | None = None,
    ) -> None:
        self.config = config or RuntimeConfig.from_env()
        self.catalog = catalog or GameCatalog(self.config.data_dir)
        self.backend = backend or FribbelsBackendClient(self.config, self.catalog)
        self.current_save_path: Path | None = None
        self._rollback_history: list[dict[str, Any]] = []
        self._last_unknown_heroes: list[str] = []

    def _unknown_hero_names(self, heroes: list[dict[str, Any]]) -> list[str]:
        known = self.catalog.hero_data
        return sorted(
            {str(h["name"]) for h in heroes if isinstance(h, dict) and h.get("name") and str(h["name"]) not in known}
        )

    def _ensure_ready(self, save_path: str | None) -> None:
        if save_path:
            self.load_and_merge(save_path=save_path)
        else:
            self.backend.ensure_running(auto_start=True)

    def _maybe_export(
        self,
        output_path: str | None,
        allow_overwrite_autosave: bool,
        heroes: list[dict[str, Any]],
        items: list[dict[str, Any]],
        *,
        backup_before_write: bool = True,
    ) -> dict[str, Any] | None:
        return (
            self._export_current_state(
                output_path=output_path,
                allow_overwrite_autosave=allow_overwrite_autosave,
                backup_before_write=backup_before_write,
                heroes=heroes,
                items=items,
            )
            if output_path
            else None
        )

    # 1. fribbels_status
    def status(self, *, auto_start: bool = False) -> dict[str, Any]:
        alive = self.backend.is_alive()
        launch_info = {
            "running": alive,
            "reused": alive and not self.backend.is_managed_running,
            "managed_pid": self.backend._managed_proc.pid if self.backend.is_managed_running else None,
        }
        if not alive and auto_start:
            launch_info = self.backend.ensure_running(auto_start=True)
            alive = bool(launch_info.get("running"))

        loaded_heroes = loaded_items = 0
        opt_in_progress, backend_unknown = False, []
        if alive:
            try:
                opt_in_progress = self.backend.in_progress()
                heroes = self.backend.get_all_heroes()
                loaded_heroes, loaded_items = len(heroes), len(self.backend.get_all_items())
                backend_unknown = self._unknown_hero_names(heroes)
            except BackendError:
                pass

        autosave, recent_saves = self.config.default_autosave_path, []
        if self.config.saves_dir.is_dir():
            try:
                jfiles = sorted(
                    (p for p in self.config.saves_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                recent_saves = [
                    {
                        "name": p.name,
                        "path": str(p),
                        "size_bytes": (st := p.stat()).st_size,
                        "mtime": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    for p in jfiles[:5]
                ]
            except OSError:
                pass

        return {
            "backend": {
                "url": self.config.backend_url,
                "running": alive,
                "reused_external": launch_info.get("reused", False),
                "managed_pid": launch_info.get("managed_pid"),
                "optimization_in_progress": opt_in_progress,
                "jar_path": str(self.config.backend_jar) if self.config.backend_jar else None,
                "jar_exists": bool(self.config.backend_jar and self.config.backend_jar.is_file()),
                "max_ram_gb": self.config.max_ram_gb,
                "gpu_enabled": self.config.enable_gpu,
            },
            "java": self.backend.java_info(),
            "saves": {
                "saves_dir": str(self.config.saves_dir),
                "saves_dir_exists": self.config.saves_dir.is_dir(),
                "default_autosave": str(autosave),
                "default_autosave_exists": autosave.is_file(),
                "current_loaded_save": str(self.current_save_path) if self.current_save_path else None,
                "recent_saves": recent_saves,
            },
            "loaded_data": {"heroes_count": loaded_heroes, "items_count": loaded_items},
            "catalog": {
                "heroes_known": len(self.catalog.hero_data),
                "artifacts_known": len(self.catalog.artifact_data),
                "zh_translations": len(self.catalog.zh_translations),
                **self._inspect_herodata_freshness(extra_unknown_heroes=backend_unknown),
            },
        }

    def _inspect_herodata_freshness(
        self,
        *,
        extra_unknown_heroes: list[str] | None = None,
        now: dt.datetime | None = None,
        rules_path: str | None = None,
    ) -> dict[str, Any]:
        stale_days = get_herodata_stale_days(rules_path=rules_path)
        herodata_path = self.config.data_dir / "cache" / "herodata.json"
        exists = herodata_path.is_file()
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=dt.timezone.utc)
        updated_at, age_days, stale, warnings = None, None, False, []
        if not exists:
            stale = True
            warnings.append(
                f"未找到本地英雄数据文件 {herodata_path}，请确认仓库 data/cache/herodata.json 完整"
                "或运行 python scripts/sync_upstream.py sync 同步上游数据。"
            )
        else:
            mtime_dt = dt.datetime.fromtimestamp(herodata_path.stat().st_mtime, tz=dt.timezone.utc)
            updated_at, age_days = (
                mtime_dt.strftime("%Y-%m-%d"),
                max(0, int((now_dt - mtime_dt).total_seconds() // 86400)),
            )
            if age_days > stale_days:
                stale = True
                warnings.append(
                    f"本地 herodata.json 距今已 {age_days} 天未更新（上次更新 {updated_at}，"
                    f"超过 {stale_days} 天阈值），可能缺少最新上线英雄或技能修正；"
                    "建议运行 python scripts/sync_upstream.py check 检查并同步上游数据。"
                )
        if missing := sorted(set(self._last_unknown_heroes) | set(extra_unknown_heroes or [])):
            stale = True
            more = f" 等共 {len(missing)} 名" if len(missing) > 8 else ""
            warnings.append(
                f"检测到存档中存在本地 herodata.json 未收录的新英雄（{'、'.join(missing[:8])}{more}）；"
                "建议运行 python scripts/sync_upstream.py sync 同步上游最新英雄数据。"
            )
        return {
            "herodata_path": str(herodata_path),
            "herodata_exists": exists,
            "herodata_updated_at": updated_at,
            "herodata_age_days": age_days,
            "herodata_stale": stale,
            "missing_heroes": missing,
            "warnings": warnings,
        }

    # 2. fribbels_backup_save
    def backup_save(
        self, *, save_path: str | None = None, backup_dir: str | None = None, label: str | None = None
    ) -> dict[str, Any]:
        src = (
            Path(save_path).expanduser() if save_path else (self.current_save_path or self.config.default_autosave_path)
        )
        if not src.is_file():
            raise FileNotFoundError(f"Save file not found for backup: {src}")
        dest_dir = Path(backup_dir).expanduser() if backup_dir else (src.parent / "backups")
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = _utc_stamp()
        clean = "".join(c for c in (label or "") if c.isalnum() or c in ("-", "_"))[:32]
        prefix, ext = f"{src.stem}-backup-{stamp}{f'-{clean}' if clean else ''}", src.suffix or ".json"
        dest, counter = dest_dir / f"{prefix}{ext}", 1
        while dest.exists():
            dest, counter = dest_dir / f"{prefix}-{counter}{ext}", counter + 1
        shutil.copy2(str(src), str(dest))
        return {
            "backed_up": True,
            "source_path": str(src.resolve()),
            "backup_path": str(dest.resolve()),
            "size_bytes": dest.stat().st_size,
            "sha256": _sha256_file(dest),
            "timestamp": stamp,
        }

    # 3. fribbels_load_and_merge
    def load_and_merge(
        self,
        *,
        save_path: str | None = None,
        merge_path: str | None = None,
        merge_mode: str = "heroes",
        hero_filter: str = "fivestar",
        enhance_limit: int = 0,
        output_path: str | None = None,
        allow_overwrite_autosave: bool = False,
        backup_before_write: bool = True,
    ) -> dict[str, Any]:
        self.backend.ensure_running(auto_start=True)
        if hero_filter not in ("optimizer", "sixstar", "fivestar"):
            raise ValueError(f"Invalid hero_filter {hero_filter!r}; expected 'optimizer', 'sixstar', or 'fivestar'.")
        if merge_mode not in ("heroes", "items"):
            raise ValueError(f"Invalid merge_mode {merge_mode!r}; expected 'heroes' or 'items'.")
        if save_path is None and merge_path is None:
            if not self.config.default_autosave_path.is_file():
                raise FileNotFoundError(
                    f"No save_path or merge_path provided, and default autosave not found at {self.config.default_autosave_path}"
                )
            save_path = str(self.config.default_autosave_path)

        actions, loaded_format = [], None
        if save_path is not None:
            sp, raw = _read_save_json(save_path, "Save")
            items, raw_heroes = augment_items(list(raw.get("items") or [])), list(raw.get("heroes") or [])
            self._last_unknown_heroes = self._unknown_hero_names(raw_heroes)
            if is_live_export_payload(raw):
                loaded_format = "live_export"
                self.backend.set_heroes([])
                self.backend.set_items([])
                self.backend.merge_heroes(
                    items,
                    build_merge_heroes(raw_heroes, self.catalog),
                    enhance_limit=enhance_limit,
                    hero_filter=hero_filter,
                )
                actions.append(f"loaded_live_export({sp.name}, filter={hero_filter})")
            else:
                loaded_format = "fribbels_save"
                valid_heroes = [h for h in raw_heroes if h.get("name") in self.catalog.hero_data]
                self.backend.set_items(items)
                self.backend.set_heroes(valid_heroes)
                actions.append(f"loaded_save({sp.name}, heroes={len(valid_heroes)}, items={len(items)})")
            self.current_save_path = sp.resolve()

        if merge_path is not None:
            mp, raw_m = _read_save_json(merge_path, "Merge")
            m_items = augment_items(list(raw_m.get("items") or []))
            if merge_mode == "items":
                self.backend.merge_items(m_items, enhance_limit=enhance_limit)
                actions.append(f"merged_items({mp.name}, items={len(m_items)}, enhance>={enhance_limit})")
            else:
                raw_mh = list(raw_m.get("heroes") or [])
                self._last_unknown_heroes = sorted(
                    set(self._last_unknown_heroes) | set(self._unknown_hero_names(raw_mh))
                )
                m_heroes = build_merge_heroes(raw_mh, self.catalog)
                self.backend.merge_heroes(m_items, m_heroes, enhance_limit=enhance_limit, hero_filter=hero_filter)
                actions.append(f"merged_heroes({mp.name}, heroes={len(m_heroes)}, filter={hero_filter})")

        all_heroes, all_items = self.backend.get_all_heroes(), self.backend.get_all_items()
        return {
            "ok": True,
            "actions": actions,
            "detected_format": loaded_format,
            "heroes_count": len(all_heroes),
            "items_count": len(all_items),
            "equipped_heroes_count": sum(1 for h in all_heroes if len(h.get("equipment") or {}) == 6),
            "builds_preserved_count": sum(len(h.get("builds") or []) for h in all_heroes),
            "conflict_check": verify_global_zero_conflicts(all_heroes, all_items),
            "export": self._maybe_export(
                output_path, allow_overwrite_autosave, all_heroes, all_items, backup_before_write=backup_before_write
            ),
        }

    # 4a. fribbels_query_heroes
    def query_heroes(
        self,
        *,
        query: str | None = None,
        stars: int | None = None,
        attribute: str | None = None,
        role: str | None = None,
        equipped_only: bool = False,
        min_spd: int | None = None,
        min_atk: int | None = None,
        min_hp: int | None = None,
        min_def: int | None = None,
        min_cr: int | None = None,
        min_cd: int | None = None,
        min_eff: int | None = None,
        min_res: int | None = None,
        min_gs: int | None = None,
        use_reforge_stats: bool = False,
        sort_by: str = "score",
        limit: int = 30,
        save_path: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_ready(save_path)
        heroes = self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats)
        attr_f = self.catalog.resolve_attribute(attribute) if attribute else None
        role_f = self.catalog.resolve_role(role) if role else None
        q_strip, stars_i = (query.strip() if query else ""), (int(stars) if stars is not None else None)
        min_checks = [
            (k, v)
            for k, v in (
                ("spd", min_spd),
                ("atk", min_atk),
                ("hp", min_hp),
                ("def", min_def),
                ("cr", min_cr),
                ("cd", min_cd),
                ("eff", min_eff),
                ("res", min_res),
                ("score", min_gs),
            )
            if v is not None
        ]
        hero_match = self.catalog.hero_matches_query

        matched = [
            h
            for h in heroes
            if (not q_strip or hero_match(str(h.get("name") or ""), q_strip) or str(h.get("id") or "") == q_strip)
            and (stars_i is None or int(h.get("stars") or 0) == stars_i)
            and (not attr_f or str(h.get("attribute") or "").lower() == attr_f)
            and (not role_f or str(h.get("role") or "").lower() == role_f)
            and (not equipped_only or (isinstance(h.get("equipment"), dict) and len(h["equipment"]) >= 6))
            and (not min_checks or all(int(h.get(k) or 0) >= mv for k, mv in min_checks))
        ]
        sk = sort_by.lower().strip()
        if sk == "name":
            matched.sort(key=lambda h: str(h.get("name") or ""))
        elif sk == "gs" or sk in _HERO_STAT_SORT_KEYS:
            field = "score" if sk == "gs" else sk
            matched.sort(key=lambda h: int(h.get(field) or 0), reverse=True)
        else:
            matched.sort(
                key=lambda h: (
                    sum(1 for sl in GEAR_SLOTS if isinstance((h.get("equipment") or {}).get(sl), dict)),
                    int(h.get("score") or 0),
                ),
                reverse=True,
            )
        return {
            "total_heroes": len(heroes),
            "matched_count": len(matched),
            "use_reforge_stats": use_reforge_stats,
            "heroes": [self._format_hero_summary(h) for h in matched[: max(1, min(int(limit), 200))]],
        }

    # 4b. fribbels_query_items
    def query_items(
        self,
        *,
        set_name: str | None = None,
        gear: str | None = None,
        rank: str | None = None,
        main_stat: str | None = None,
        substat: str | None = None,
        min_level: int | None = None,
        max_level: int | None = None,
        min_enhance: int | None = None,
        max_enhance: int | None = None,
        min_spd: int | None = None,
        max_spd: int | None = None,
        min_gs: int | None = None,
        max_gs: int | None = None,
        use_reforged_gs: bool = False,
        equipped: str = "all",
        equipped_by: str | None = None,
        locked: bool | None = None,
        reforgeable_only: bool = False,
        sort_by: str = "gs",
        limit: int = 30,
        save_path: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_ready(save_path)
        items, cat = self.backend.get_all_items(), self.catalog
        set_f = cat.resolve_set(set_name) if set_name else None
        gear_f = cat.resolve_gear(gear) if gear else None
        rank_f = cat.resolve_rank(rank) if rank else None
        main_f = cat.resolve_stat(main_stat) if main_stat else None
        sub_f = cat.resolve_stat(substat) if substat else None
        eq_mode = equipped.lower().strip()
        if eq_mode not in ("all", "true", "false", "equipped", "unequipped"):
            raise ValueError(f"Invalid equipped filter: {equipped!r}")
        req_eq = True if eq_mode in ("true", "equipped") else (False if eq_mode in ("false", "unequipped") else None)
        lock_f = None if locked is None else bool(locked)
        eq_cache: dict[str, bool] = {}

        sk = sort_by.lower().strip()
        sort_mode = (
            0
            if sk in ("spd", "speed")
            else (
                1 if sk in ("reforged_gs", "reforgedwss") else (2 if sk == "enhance" else (3 if sk == "level" else 4))
            )
        )
        gs_key = "reforgedWss" if use_reforged_gs else "wss"
        matched: list[tuple[int, int, dict[str, Any]]] = []
        raw_set_dist: dict[str, int] = {}
        raw_gear_dist: dict[str, int] = {}
        reforge_count = 0

        for it in items:
            raw_set, raw_gear = it.get("set") or "", it.get("gear") or ""
            if (set_f and raw_set != set_f) or (gear_f and raw_gear != gear_f) or (rank_f and it.get("rank") != rank_f):
                continue
            if (main_f and (it.get("main") or {}).get("type") != main_f) or (
                sub_f and not any(s.get("type") == sub_f for s in (it.get("substats") or ()))
            ):
                continue
            lvl, enh = int(it.get("level") or 0), int(it.get("enhance") or 0)
            if (
                (min_level is not None and lvl < min_level)
                or (max_level is not None and lvl > max_level)
                or (min_enhance is not None and enh < min_enhance)
                or (max_enhance is not None and enh > max_enhance)
            ):
                continue
            aug = it.get("augmentedStats")
            spd_val = int(aug.get("Speed") or 0) if aug else 0
            if (min_spd is not None and spd_val < min_spd) or (max_spd is not None and spd_val > max_spd):
                continue
            gs_val = int(it.get(gs_key) or 0)
            if (min_gs is not None and gs_val < min_gs) or (max_gs is not None and gs_val > max_gs):
                continue
            if req_eq is not None and bool(it.get("equippedById")) != req_eq:
                continue
            if equipped_by:
                eq_name = str(it.get("equippedByName") or "")
                if not eq_name or not eq_cache.setdefault(eq_name, cat.hero_matches_query(eq_name, equipped_by)):
                    continue
            if lock_f is not None and is_locked(it) != lock_f:
                continue
            can_ref = lvl == 85 and enh == 15 and is_reforgeable_now(it)
            if reforgeable_only and not can_ref:
                continue
            if can_ref:
                reforge_count += 1
            raw_set_dist[raw_set] = raw_set_dist.get(raw_set, 0) + 1
            raw_gear_dist[raw_gear] = raw_gear_dist.get(raw_gear, 0) + 1
            if sort_mode == 4:
                k1, k2 = gs_val, spd_val
            elif sort_mode == 0:
                k1, k2 = spd_val, int(it.get("reforgedWss") or 0)
            elif sort_mode == 1:
                k1, k2 = int(it.get("reforgedWss") or 0), spd_val
            elif sort_mode == 2:
                k1, k2 = enh, int(it.get("wss") or 0)
            else:
                k1, k2 = lvl, int(it.get("wss") or 0)
            matched.append((k1, k2, it))

        matched.sort(key=itemgetter(0, 1), reverse=True)
        set_dist: dict[str, int] = {}
        for k, v in raw_set_dist.items():
            zh = cat.set_zh(str(k))
            set_dist[zh] = set_dist.get(zh, 0) + v
        gear_dist: dict[str, int] = {}
        for k, v in raw_gear_dist.items():
            zh = cat.gear_zh(str(k))
            gear_dist[zh] = gear_dist.get(zh, 0) + v
        return {
            "total_items": len(items),
            "matched_count": len(matched),
            "reforgeable_now_count": reforge_count,
            "by_set_zh": dict(sorted(set_dist.items(), key=itemgetter(1), reverse=True)),
            "by_gear_zh": gear_dist,
            "items": [self._format_item_summary(it) for _, _, it in matched[: max(1, min(int(limit), 200))]],
        }

    # 5. fribbels_optimize
    def optimize(
        self,
        *,
        hero: str,
        sets: list[Any] | None = None,
        sets_one: list[str] | None = None,
        sets_two: list[str] | None = None,
        sets_three: list[str] | None = None,
        exclude_sets: list[str] | None = None,
        necklace_mains: list[str] | None = None,
        ring_mains: list[str] | None = None,
        boots_mains: list[str] | None = None,
        stat_limits: dict[str, Any] | None = None,
        predict_reforges: bool = True,
        use_substat_mods: bool = False,
        mod_options: dict[str, Any] | None = None,
        allow_equipped_items: bool = False,
        allow_locked_items: bool = False,
        keep_current_items: bool = False,
        only_maxed_gear: bool = False,
        ordered_hero_priority: bool = False,
        exclude_heroes: list[str] | None = None,
        exclude_item_ids: list[str] | None = None,
        min_enhance: int = 15,
        min_item_gs: int | None = None,
        max_item_gs: int | None = None,
        stat_priority: dict[str, float] | None = None,
        top_percent: float = 100.0,
        max_permutations: int = 500_000_000,
        sort_by: str = "score",
        sort_order: str = "desc",
        top_n: int = 10,
        save_path: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_ready(save_path)
        if self.backend.in_progress():
            raise BackendError("An optimization is already running in backend.jar. Cancel or wait before retrying.")

        all_heroes = self.backend.get_all_heroes(use_reforge_stats=predict_reforges)
        target_hero = self._resolve_loaded_hero(hero, all_heroes)
        hero_id = str(target_hero["id"])
        hero_resp = self.backend.get_hero_by_id(hero_id, use_reforge_stats=predict_reforges)
        hero_obj, base_stats = hero_resp.get("hero") or target_hero, hero_resp.get("baseStats")
        if not isinstance(base_stats, dict):
            raise BackendError(f"Backend did not return baseStats for hero {hero_obj.get('name')!r}.")

        s1, s2, s3, set_format = _compute_set_groups_and_format(sets, sets_one, sets_two, sets_three, self.catalog)
        excl_sets = [self.catalog.resolve_set(x) for x in (exclude_sets or [])]
        neck_f, ring_f, boots_f = (
            [self.catalog.resolve_stat(x) for x in (lst or [])] for lst in (necklace_mains, ring_mains, boots_mains)
        )
        excluded_hero_ids = self._resolve_hero_id_set(exclude_heroes, all_heroes)
        excluded_item_set = {str(x) for x in (exclude_item_ids or [])}

        all_items = self.backend.get_all_items()
        allowed_sets = (set(s1) | set(s2) | set(s3)) if set_format in (1, 5) else None
        excl_set_s = set(excl_sets)
        higher_ids = set()
        if ordered_hero_priority:
            for h in all_heroes:
                if str(h.get("id")) == hero_id:
                    break
                higher_ids.add(str(h.get("id")))
        keep_slots = (
            {v["gear"] for v in (hero_obj.get("equipment") or {}).values() if isinstance(v, dict) and v.get("gear")}
            if keep_current_items
            else set()
        )
        main_filters = {k: set(v) for k, v in (("Necklace", neck_f), ("Ring", ring_f), ("Boots", boots_f)) if v}
        gs_key = "reforgedWss" if predict_reforges else "wss"

        filtered = [
            copy.deepcopy(it)
            for it in all_items
            for eq_by, on_t, g in ((it.get("equippedById"), it.get("equippedById") == hero_id, it.get("gear")),)
            if not (min_enhance > 0 and int(it.get("enhance") or 0) < int(min_enhance))
            and not (excl_set_s and it.get("set") in excl_set_s)
            and not (excluded_hero_ids and not on_t and eq_by in excluded_hero_ids)
            and not (excluded_item_set and str(it.get("id")) in excluded_item_set)
            and not (allowed_sets is not None and it.get("set") not in allowed_sets)
            and not (not allow_equipped_items and eq_by and not on_t)
            and not (not allow_locked_items and not on_t and is_locked(it))
            and not (only_maxed_gear and (int(it.get("enhance") or 0) != 15 or is_reforgeable_now(it)))
            and not (higher_ids and eq_by in higher_ids)
            and not (keep_slots and g in keep_slots and not on_t)
            and not (g in main_filters and (it.get("main") or {}).get("type") not in main_filters[g])
            and not (min_item_gs is not None and int(it.get(gs_key) or 0) < int(min_item_gs))
            and not (max_item_gs is not None and int(it.get(gs_key) or 0) > int(max_item_gs))
        ]

        eff_reforge = bool(predict_reforges or use_substat_mods)
        items = augment_items(filtered) if eff_reforge else filtered
        if use_substat_mods:
            mo = mod_options or {}
            keep_stats = [
                self.catalog.resolve_stat(s) for s in (mo.get("keep_stats") or hero_obj.get("keepStats") or [])
            ]
            if not keep_stats:
                raise ValueError("use_substat_mods=True requires mod_options.keep_stats (or hero.keepStats).")
            items = apply_substat_mods(
                items,
                keep_stats=keep_stats,
                discard_stats=[
                    self.catalog.resolve_stat(s)
                    for s in (mo.get("discard_stats") or hero_obj.get("discardStats") or [])
                ],
                ignore_stats=[
                    self.catalog.resolve_stat(s) for s in (mo.get("ignore_stats") or hero_obj.get("ignoreStats") or [])
                ],
                mod_grade=str(mo.get("mod_grade") or hero_obj.get("modGrade") or "greater"),
                roll_quality=float(
                    mo["roll_quality"] if mo.get("roll_quality") is not None else (hero_obj.get("rollQuality") or 50)
                ),
                limit_rolls=int(mo.get("limit_rolls") or hero_obj.get("limitRolls") or 1),
                keep_stat_options=str(mo.get("keep_stat_options") or hero_obj.get("keepStatOptions") or "neverReplace"),
            )
        else:
            for it in items:
                it["modId"] = it["id"]

        if stat_priority and top_percent < 100:
            items = apply_priority_filter(
                items,
                all_items,
                base_stats,
                priorities=stat_priority,
                top_percent=float(top_percent),
                predict_reforges=eff_reforge,
            )

        counts_by_slot = {slot: sum(1 for it in items if it.get("gear") == slot) for slot in GEAR_SLOTS}
        if missing_slots := [f"{sl}({self.catalog.gear_zh(sl)})" for sl, cnt in counts_by_slot.items() if cnt == 0]:
            return {
                "ok": False,
                "hero": self._format_hero_summary(hero_obj),
                "candidate_counts": counts_by_slot,
                "error": f"No candidate items available for slot(s): {', '.join(missing_slots)}. Relax filters or allow equipped items.",
                "results_count": 0,
                "builds": [],
            }

        permutations = 1
        for cnt in counts_by_slot.values():
            permutations *= cnt
        if max_permutations and max_permutations > 0 and permutations > max_permutations:
            return {
                "ok": False,
                "hero": self._format_hero_summary(hero_obj),
                "candidate_counts": counts_by_slot,
                "estimated_permutations": permutations,
                "max_permutations": max_permutations,
                "error": (
                    f"组合空间过大（{permutations:,} > 上限 {max_permutations:,}）。"
                    "请增加 sets / 主属性 / min_item_gs 或设置 stat_priority + top_percent（如 30%）收敛搜索，"
                    "或显式传 max_permutations=0 放开上限。"
                ),
                "results_count": 0,
                "builds": [],
            }

        sort_col = "score" if sort_by.lower().strip() == "gs" else sort_by.lower().strip()
        if sort_col not in VALID_SORT_COLUMNS:
            raise ValueError(f"Unsupported sort_by column: {sort_by!r}")
        sort_dir = "asc" if str(sort_order).lower() == "asc" else "desc"

        req_payload: dict[str, Any] = {
            "requestType": "OptimizationRequest",
            "heroId": hero_id,
            "hero": hero_obj,
            "items": items,
            "inputSets": [s1, s2, s3],
            "inputSetsOne": s1,
            "inputSetsTwo": s2,
            "inputSetsThree": s3,
            "inputExcludeSet": excl_sets,
            "excludeFilter": sorted(excluded_hero_ids),
            "excludedGearIds": sorted(excluded_item_set),
            "inputNecklaceStat": neck_f,
            "inputRingStat": ring_f,
            "inputBootsStat": boots_f,
            "inputPredictReforges": eff_reforge,
            "inputSubstatMods": bool(use_substat_mods),
            "inputAllowLockedItems": bool(allow_locked_items),
            "inputAllowEquippedItems": bool(allow_equipped_items),
            "inputOrderedHeroPriority": bool(ordered_hero_priority),
            "inputKeepCurrentItems": bool(keep_current_items),
            "inputOnlyMaxedGear": bool(only_maxed_gear),
            "setFormat": set_format,
            **{k: int(base_stats.get(k, 0) or 0) for k in ("atk", "hp", "def", "cr", "cd", "eff", "res", "spd", "dac")},
            **{k: float(hero_obj.get(k, 0) or 0) for k in ("artifactAttack", "artifactHealth", "artifactDefense")},
        }
        for k, v in (stat_limits or {}).items():
            if v is None:
                continue
            kn = str(k).lower().strip()
            if kn in _LIMIT_FIELD_MAP:
                req_payload[_LIMIT_FIELD_MAP[kn]] = int(v)
            elif k in _LIMIT_FIELD_VALUES:
                req_payload[k] = int(v)
            else:
                raise ValueError(f"Unknown stat_limits key: {k!r}")

        exec_id = self.backend.prepare_execution()
        req_payload["executionId"] = exec_id
        try:
            opt_res = self.backend.submit_optimization_request(req_payload)
            total_results, total_searched = int(opt_res.get("results", 0) or 0), int(opt_res.get("searched", 0) or 0)
            rows_resp = self.backend.get_result_rows(
                execution_id=exec_id,
                hero_id=hero_id,
                start_row=0,
                end_row=max(1, min(int(top_n), 50)),
                sort_column=sort_col,
                sort_order=sort_dir,
            )
            raw_rows = [r for r in (rows_resp.get("heroStats") or []) if isinstance(r, dict)]
        finally:
            try:
                self.backend.delete_execution(exec_id)
            except BackendError:
                pass

        item_by_id, current_stats = {str(it.get("id")): it for it in all_items}, _extract_stats(hero_obj)
        formatted_builds: list[dict[str, Any]] = []
        for rank_idx, row in enumerate(raw_rows, start=1):
            row_stats, row_ids, pieces, conflicts_with = _extract_stats(row), list(row.get("items") or []), [], []
            for iid in row_ids:
                if it := item_by_id.get(str(iid)):
                    eq_oid, eq_oname = it.get("equippedById"), it.get("equippedByName")
                    if eq_oid and str(eq_oid) != hero_id:
                        conflicts_with.append(
                            {
                                "item_id": str(iid),
                                "gear_zh": self.catalog.gear_zh(str(it.get("gear") or "")),
                                "owner": str(eq_oname or ""),
                                "owner_zh": self.catalog.hero_zh(eq_oname),
                            }
                        )
                    pieces.append(self._format_item_summary(it))
            active_sets = self.catalog.sets_array_to_names(row.get("sets"))
            formatted_builds.append(
                {
                    "rank": rank_idx,
                    "stats": row_stats,
                    "delta_vs_current": {k: row_stats[k] - current_stats[k] for k in STAT_DELTA_KEYS},
                    "sets": active_sets,
                    "sets_zh": " + ".join(s["set_zh"] for s in active_sets) if active_sets else "散件",
                    "upgrades_needed": int(row.get("upgrades") or 0),
                    "conversions_needed": int(row.get("conversions") or 0),
                    "equipped_on_others_count": len(conflicts_with),
                    "conflicts_with": conflicts_with,
                    "item_ids": row_ids,
                    "mods": [m for m in (row.get("mods") or []) if m is not None],
                    "items": pieces,
                }
            )
        return {
            "ok": True,
            "hero": self._format_hero_summary(hero_obj),
            "search_summary": {
                "estimated_permutations": permutations,
                "candidate_counts": counts_by_slot,
                "searched": total_searched,
                "results_found": total_results,
                "set_format": set_format,
                "sets_required": [[self.catalog.set_zh(s) for s in grp] for grp in (s1, s2, s3) if grp],
                "predict_reforges": eff_reforge,
                "use_substat_mods": bool(use_substat_mods),
                "sort_by": sort_col,
                "sort_order": sort_dir,
            },
            "builds": formatted_builds,
        }

    # 6. fribbels_apply_build
    def apply_build(
        self,
        *,
        action: str = "apply",
        hero: str | None = None,
        item_ids: list[str] | None = None,
        build_name: str | None = None,
        allow_steal: bool = False,
        protected_heroes: list[str] | None = None,
        save_previous_build: bool = True,
        rollback_id: str | None = None,
        output_path: str | None = None,
        allow_overwrite_autosave: bool = False,
        use_reforge_stats: bool = False,
    ) -> dict[str, Any]:
        self.backend.ensure_running(auto_start=True)
        act = action.lower().strip()
        if act not in ("apply", "rollback", "save_build", "list_builds", "export"):
            raise ValueError(f"Invalid action {action!r}; expected apply/rollback/save_build/list_builds/export.")
        if act == "export":
            target_out = output_path or str(self.config.saves_dir / "exports" / f"fribbels-export-{_utc_stamp()}.json")
            all_heroes, all_items = (
                self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats),
                self.backend.get_all_items(),
            )
            cc = verify_global_zero_conflicts(all_heroes, all_items)
            if not cc["ok"]:
                raise ValueError(f"Refusing to export save with equipment conflicts: {cc}")
            return {
                "ok": True,
                "action": "export",
                "conflict_check": cc,
                "export": self._export_current_state(
                    output_path=target_out,
                    allow_overwrite_autosave=allow_overwrite_autosave,
                    backup_before_write=True,
                    heroes=all_heroes,
                    items=all_items,
                ),
            }
        if act == "rollback":
            return self._rollback_build(
                hero=hero,
                rollback_id=rollback_id,
                output_path=output_path,
                allow_overwrite_autosave=allow_overwrite_autosave,
                use_reforge_stats=use_reforge_stats,
            )
        if not hero:
            raise ValueError(f"Action {act!r} requires 'hero' parameter.")

        all_heroes = self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats)
        target_hero = self._resolve_loaded_hero(hero, all_heroes)
        hero_id = str(target_hero["id"])
        if act == "list_builds":
            builds = list(target_hero.get("builds") or [])
            return {
                "ok": True,
                "action": "list_builds",
                "hero": self._format_hero_summary(target_hero),
                "builds_count": len(builds),
                "builds": [
                    {
                        "name": b.get("name") or "(未命名)",
                        "items": b.get("items") or [],
                        "stats": _extract_stats(b),
                        "sets": self.catalog.sets_array_to_names(b.get("sets")),
                    }
                    for b in builds
                ],
            }
        if act == "save_build":
            return {
                "ok": True,
                "action": "save_build",
                "hero": self._format_hero_summary(target_hero),
                "saved_build": self._save_current_hero_build(target_hero, name=build_name or f"存档-{_utc_stamp()}"),
            }

        if not item_ids:
            raise ValueError("apply requires non-empty 'item_ids' list.")
        norm_ids = [str(x) for x in item_ids]
        if len(set(norm_ids)) != len(norm_ids):
            raise ValueError(f"Duplicate item IDs in build: {norm_ids}")
        item_by_id = {str(it.get("id")): it for it in self.backend.get_all_items()}
        if missing := [iid for iid in norm_ids if iid not in item_by_id]:
            raise ValueError(f"Item ID(s) not found in loaded inventory: {missing}")

        seen_slots: dict[str, str] = {}
        for iid in norm_ids:
            slot = str(item_by_id[iid].get("gear") or "")
            if slot in seen_slots:
                raise ValueError(
                    f"Duplicate gear slot {slot}({self.catalog.gear_zh(slot)}): items {seen_slots[slot]} and {iid}"
                )
            seen_slots[slot] = iid

        protected_ids = self._resolve_hero_id_set(protected_heroes, all_heroes)
        conflicts, affected_owner_ids = [], set()
        for iid in norm_ids:
            it = item_by_id[iid]
            eq_by = it.get("equippedById")
            if eq_by and str(eq_by) != hero_id:
                owner_name = str(it.get("equippedByName") or "")
                conflicts.append(
                    {
                        "item_id": iid,
                        "gear": it.get("gear"),
                        "gear_zh": self.catalog.gear_zh(str(it.get("gear") or "")),
                        "current_owner_id": str(eq_by),
                        "current_owner": owner_name,
                        "current_owner_zh": self.catalog.hero_zh(owner_name),
                        "protected": str(eq_by) in protected_ids,
                    }
                )
                affected_owner_ids.add(str(eq_by))
        if conflicts and not allow_steal:
            summary = "; ".join(f"{c['gear_zh']}({c['item_id']})正穿在{c['current_owner_zh']}身上" for c in conflicts)
            raise ValueError(
                f"全局零冲突校验拦截：有 {len(conflicts)} 件装备正被其他英雄穿戴（{summary}）。如确认替换请显式传 allow_steal=True。"
            )
        if protected_hits := [c for c in conflicts if c["protected"]]:
            raise ValueError(
                f"受保护角色拦截：禁止拆取 {', '.join(sorted({c['current_owner_zh'] for c in protected_hits}))} 的装备。"
            )

        before_stats = _extract_stats(target_hero)
        prev_ids = [
            str(it["id"])
            for it in (target_hero.get("equipment") or {}).values()
            if isinstance(it, dict) and it.get("id")
        ]
        saved_prev = (
            self._save_current_hero_build(target_hero, name=f"改动前-{_utc_stamp()}")
            if (save_previous_build and len(prev_ids) == 6)
            else None
        )
        hero_by_id = {str(h.get("id")): h for h in all_heroes}
        affected_snap = [
            {
                "hero_id": oid,
                "hero_name": oh.get("name"),
                "previous_item_ids": [
                    str(it["id"])
                    for it in (oh.get("equipment") or {}).values()
                    if isinstance(it, dict) and it.get("id")
                ],
            }
            for oid in sorted(affected_owner_ids)
            if (oh := hero_by_id.get(oid))
        ]
        rb_id = f"rb-{_utc_stamp()}-{uuid.uuid4().hex[:6]}"
        self._rollback_history.append(
            {
                "rollback_id": rb_id,
                "hero_id": hero_id,
                "hero_name": target_hero.get("name"),
                "previous_item_ids": prev_ids,
                "applied_item_ids": norm_ids,
                "affected_owners": affected_snap,
            }
        )

        self.backend.unequip_hero_by_id(hero_id)
        self.backend.equip_items_on_hero(hero_id, norm_ids, use_reforge_stats=use_reforge_stats)
        after_heroes, after_items = (
            self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats),
            self.backend.get_all_items(),
        )
        cc = verify_global_zero_conflicts(after_heroes, after_items)
        if not cc["ok"]:
            raise RuntimeError(f"Post-apply global conflict check failed: {cc}")
        updated = next(h for h in after_heroes if str(h.get("id")) == hero_id)
        if build_name and len(norm_ids) == 6:
            self._save_current_hero_build(updated, name=build_name)
        after_stats = _extract_stats(updated)
        return {
            "ok": True,
            "action": "apply",
            "rollback_id": rb_id,
            "hero": self._format_hero_summary(updated),
            "before_stats": before_stats,
            "after_stats": after_stats,
            "delta_stats": {k: after_stats[k] - before_stats[k] for k in STAT_DELTA_KEYS},
            "saved_previous_build": saved_prev,
            "stolen_from": conflicts,
            "conflict_check": cc,
            "export": self._maybe_export(output_path, allow_overwrite_autosave, after_heroes, after_items),
        }

    def _rollback_build(
        self,
        *,
        hero: str | None,
        rollback_id: str | None,
        output_path: str | None,
        allow_overwrite_autosave: bool,
        use_reforge_stats: bool,
    ) -> dict[str, Any]:
        if not self._rollback_history:
            raise ValueError("No rollback snapshots available in current session.")
        if rollback_id:
            snap = next((s for s in reversed(self._rollback_history) if s["rollback_id"] == rollback_id), None)
            if snap is None:
                raise ValueError(f"Rollback snapshot not found: {rollback_id!r}")
        elif hero:
            hid = str(self._resolve_loaded_hero(hero, self.backend.get_all_heroes())["id"])
            snap = next((s for s in reversed(self._rollback_history) if s["hero_id"] == hid), None)
            if snap is None:
                raise ValueError(f"No rollback snapshot found for hero {hero!r}.")
        else:
            snap = self._rollback_history[-1]
        for ahid in [snap["hero_id"], *(o["hero_id"] for o in snap["affected_owners"])]:
            self.backend.unequip_hero_by_id(ahid)
        if snap["previous_item_ids"]:
            self.backend.equip_items_on_hero(
                snap["hero_id"], snap["previous_item_ids"], use_reforge_stats=use_reforge_stats
            )
        for owner in snap["affected_owners"]:
            if owner["previous_item_ids"]:
                self.backend.equip_items_on_hero(
                    owner["hero_id"], owner["previous_item_ids"], use_reforge_stats=use_reforge_stats
                )
        all_heroes, all_items = (
            self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats),
            self.backend.get_all_items(),
        )
        restored = next((h for h in all_heroes if str(h.get("id")) == snap["hero_id"]), None)
        return {
            "ok": True,
            "action": "rollback",
            "rollback_id": snap["rollback_id"],
            "hero": self._format_hero_summary(restored) if restored else None,
            "conflict_check": verify_global_zero_conflicts(all_heroes, all_items),
            "export": self._maybe_export(output_path, allow_overwrite_autosave, all_heroes, all_items),
        }

    # 7. fribbels_eval_enhance & 8. fribbels_upstream
    def eval_enhance(
        self,
        *,
        min_level: int = 85,
        min_enhance: int = 0,
        max_enhance: int = 12,
        top_n: int = 15,
        include_equipped: bool = True,
        target_gs_reforged: int = 66,
        save_path: str | None = None,
        rules_path: str | None = None,
    ) -> dict[str, Any]:
        extra_unknown: list[str] = []
        if save_path:
            sp = Path(save_path).expanduser()
            if not sp.is_file():
                raise FileNotFoundError(f"Save file not found: {sp}")
            raw = json.loads(sp.read_text(encoding="utf-8"))
            items, extra_unknown = list(raw.get("items") or []), self._unknown_hero_names(list(raw.get("heroes") or []))
        else:
            self.backend.ensure_running(auto_start=True)
            items = self.backend.get_all_items()
        return evaluate_enhance_and_reforge(
            items,
            self.catalog,
            min_level=min_level,
            min_enhance=min_enhance,
            max_enhance=max_enhance,
            top_n=top_n,
            include_equipped=include_equipped,
            target_gs_reforged=target_gs_reforged,
            herodata_status=self._inspect_herodata_freshness(extra_unknown_heroes=extra_unknown, rules_path=rules_path),
            rules_path=rules_path,
        )

    def upstream(self, *, fetch: bool = True) -> dict[str, Any]:
        from scripts.sync_upstream import check_upstream

        return check_upstream(fetch=fetch, repo_dir=self.config.repo_dir)

    # Helpers
    def _resolve_hero_id_set(self, queries: list[str] | None, heroes: list[dict[str, Any]]) -> set[str]:
        ids: set[str] = set()
        for q in queries or ():
            try:
                ids.add(str(self._resolve_loaded_hero(q, heroes)["id"]))
            except ValueError:
                ids.add(str(q))
        return ids

    def _resolve_loaded_hero(self, query: str, heroes: list[dict[str, Any]]) -> dict[str, Any]:
        q = query.strip()
        if not q:
            raise ValueError("Hero query cannot be empty.")
        if hit := next((h for h in heroes if str(h.get("id") or "") == q), None):
            return hit
        canonical = self.catalog.resolve_hero_name(q)
        if canonical and (hit := next((h for h in heroes if str(h.get("name") or "") == canonical), None)):
            return hit
        matches = [h for h in heroes if self.catalog.hero_matches_query(str(h.get("name") or ""), q)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            for h in matches:
                name = str(h.get("name") or "")
                if name.lower() == q.lower() or self.catalog.hero_zh(name) == q:
                    return h
            names = ", ".join(f"{self.catalog.hero_zh(h.get('name'))}({h.get('name')})" for h in matches[:8])
            raise ValueError(f"Ambiguous hero query {query!r}; matched: {names}")
        raise ValueError(
            f"Hero {query!r} not found in loaded save (loaded {len(heroes)} heroes; catalog resolved={canonical!r})."
        )

    def _save_current_hero_build(self, hero_obj: dict[str, Any], *, name: str) -> dict[str, Any]:
        equip = hero_obj.get("equipment") or {}
        ordered_ids = [
            str(equip[sl]["id"])
            for sl in GEAR_SLOTS
            if sl in equip and isinstance(equip[sl], dict) and equip[sl].get("id")
        ]
        if len(ordered_ids) != 6:
            raise ValueError(
                f"Hero {self.catalog.hero_zh(hero_obj.get('name'))} only has {len(ordered_ids)}/6 items equipped; cannot save full build."
            )
        self.backend.add_build(
            str(hero_obj["id"]),
            {
                "name": name,
                "items": ordered_ids,
                "sets": hero_obj.get("sets") or [0] * 24,
                "mods": [None] * 6,
                "property": "star",
                **_extract_stats(hero_obj),
            },
        )
        return {"name": name, "items": ordered_ids}

    def _export_current_state(
        self,
        *,
        output_path: str,
        allow_overwrite_autosave: bool,
        backup_before_write: bool,
        heroes: list[dict[str, Any]],
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        dest = Path(output_path).expanduser().resolve()
        if dest.name.lower() == "autosave.json" and not allow_overwrite_autosave:
            raise ValueError(
                f"Refusing to overwrite autosave.json ({dest}) without allow_overwrite_autosave=True. "
                "Export to an independent .json path or explicitly set allow_overwrite_autosave=True."
            )
        backup_info = (
            self.backup_save(save_path=str(dest), label="pre-write")
            if (dest.is_file() and backup_before_write)
            else None
        )
        _atomic_write_json(dest, {"heroes": heroes, "items": items})
        return {
            "path": str(dest),
            "heroes_count": len(heroes),
            "items_count": len(items),
            "size_bytes": dest.stat().st_size,
            "backup_before_write": backup_info,
        }

    def _format_hero_summary(self, h: dict[str, Any]) -> dict[str, Any]:
        name, equip, cat = str(h.get("name") or ""), h.get("equipment") or {}, self.catalog
        eq_slots = {
            cat.gear_zh(sl): {
                "id": it.get("id"),
                "set_zh": cat.set_zh(str(it.get("set") or "")),
                "enhance": int(it.get("enhance") or 0),
                "level": int(it.get("level") or 0),
                "gs": int(it.get("wss") or 0),
                "reforged_gs": int(it.get("reforgedWss") or 0),
            }
            for sl in GEAR_SLOTS
            if isinstance(equip, dict) and isinstance(it := equip.get(sl), dict)
        }
        hero_sets = cat.sets_array_to_names(h.get("sets"))
        if not hero_sets and isinstance(equip, dict) and equip:
            counts: dict[str, int] = {}
            for sl in GEAR_SLOTS:
                if isinstance(it := equip.get(sl), dict) and it.get("set"):
                    sn = str(it["set"])
                    counts[sn] = counts.get(sn, 0) + 1
            hero_sets = [
                {"set": sn, "set_zh": cat.set_zh(sn)}
                for sn, cnt in counts.items()
                for _ in range(cnt // SET_PIECES.get(sn, 2))
            ]
        return {
            "id": h.get("id"),
            "name": name,
            "name_zh": cat.hero_zh(name),
            "stars": int(h.get("stars") or 0),
            "rarity": int(h.get("rarity") or 0),
            "attribute": h.get("attribute"),
            "attribute_zh": cat.attribute_zh(h.get("attribute")),
            "role": h.get("role"),
            "role_zh": cat.role_zh(h.get("role")),
            "artifact": h.get("artifactName"),
            "artifact_zh": cat.artifact_zh(h.get("artifactName")),
            "artifact_level": h.get("artifactLevel"),
            "equipped_pieces": len(eq_slots),
            "sets": hero_sets,
            "sets_zh": " + ".join(s["set_zh"] for s in hero_sets) if hero_sets else "散件",
            "stats": _extract_stats(h),
            "builds_count": len(h.get("builds") or []),
            "equipment": eq_slots,
        }

    def _format_item_summary(self, it: dict[str, Any]) -> dict[str, Any]:
        cat, main = self.catalog, it.get("main") or {}
        gear, set_en, rank, main_type, eq_by = (
            str(it.get("gear") or ""),
            str(it.get("set") or ""),
            str(it.get("rank") or ""),
            str(main.get("type") or ""),
            it.get("equippedByName"),
        )
        subs = [
            f"{cat.stat_zh(st)}+{s.get('value', 0)}{'%' if 'Percent' in st else ''}"
            for s in (it.get("substats") or ())
            for st in (str(s.get("type") or ""),)
        ]
        return {
            "id": it.get("id"),
            "gear": gear,
            "gear_zh": cat.gear_zh(gear),
            "set": set_en,
            "set_zh": cat.set_zh(set_en),
            "rank": rank,
            "rank_zh": cat.rank_zh(rank),
            "level": int(it.get("level") or 0),
            "enhance": int(it.get("enhance") or 0),
            "main_stat": main_type,
            "main_stat_zh": f"{cat.stat_zh(main_type)} {main.get('value', 0)}",
            "substats_zh": subs,
            "speed": int((it.get("augmentedStats") or {}).get("Speed") or 0),
            "gs": int(it.get("wss") or 0),
            "reforged_gs": int(it.get("reforgedWss") or 0),
            "reforgeable_now": is_reforgeable_now(it),
            "locked": is_locked(it),
            "storage": bool(it.get("storage", False)),
            "equipped_by": eq_by,
            "equipped_by_zh": cat.hero_zh(eq_by) if eq_by else None,
        }
