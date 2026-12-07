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
from local_mcp.evaluator import (
    HERODATA_STALE_DAYS,
    evaluate_enhance_and_reforge,
    get_herodata_stale_days,
    is_locked,
)
from local_mcp.i18n import GEAR_SLOTS, SET_PIECES, GameCatalog

VALID_SORT_COLUMNS = {
    "atk", "hp", "def", "spd", "cr", "cd", "eff", "res", "dac", "cp",
    "hpps", "ehp", "ehpps", "dmg", "dmgps", "mcdmg", "mcdmgps", "dmgh", "dmgd",
    "s1", "s2", "s3", "upgrades", "conversions", "eq", "score", "bs", "priority",
}

STAT_DELTA_KEYS = ("atk", "hp", "def", "spd", "cr", "cd", "eff", "res", "ehp", "cp", "dmg", "mcdmg", "score", "bs")


def _utc_stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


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


def verify_global_zero_conflicts(heroes: list[dict[str, Any]], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify no item is simultaneously equipped on >1 hero and hero<->item references match."""
    owner_by_item: dict[str, list[dict[str, str]]] = {}
    for hero in heroes:
        hid = str(hero.get("id") or "")
        hname = str(hero.get("name") or "")
        equip = hero.get("equipment") or {}
        if not isinstance(equip, dict):
            continue
        for slot, it in equip.items():
            if not isinstance(it, dict) or not it.get("id"):
                continue
            iid = str(it["id"])
            owner_by_item.setdefault(iid, []).append({"hero_id": hid, "hero_name": hname, "slot": str(slot)})

    duplicates = {iid: owners for iid, owners in owner_by_item.items() if len(owners) > 1}
    mismatches: list[dict[str, Any]] = []
    for it in items:
        iid = str(it.get("id") or "")
        eq_by = it.get("equippedById")
        owners = owner_by_item.get(iid, [])
        if eq_by and not any(o["hero_id"] == eq_by for o in owners):
            mismatches.append({"item_id": iid, "item_equippedById": eq_by, "hero_owners": owners})
        elif not eq_by and owners:
            mismatches.append({"item_id": iid, "item_equippedById": None, "hero_owners": owners})

    return {
        "ok": len(duplicates) == 0 and len(mismatches) == 0,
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
    """Resolve CN/EN set filters into Fribbels (inputSetsOne, Two, Three, setFormat)."""
    if sets_one is not None or sets_two is not None or sets_three is not None:
        s1 = [catalog.resolve_set(x) for x in (sets_one or [])]
        s2 = [catalog.resolve_set(x) for x in (sets_two or [])]
        s3 = [catalog.resolve_set(x) for x in (sets_three or [])]
    elif sets:
        # Support either flat list like ["速度套", "穿透套"] or grouped [["SpeedSet"], ["PenetrationSet", "CriticalSet"]]
        if all(isinstance(x, str) for x in sets):
            resolved = [catalog.resolve_set(x) for x in sets]
            four_pcs = [s for s in resolved if SET_PIECES[s] == 4]
            two_pcs = [s for s in resolved if SET_PIECES[s] == 2]
            if len(four_pcs) > 1:
                raise ValueError(f"Cannot require multiple 4-piece sets simultaneously: {four_pcs}. Use nested list for OR.")
            if four_pcs:
                if len(two_pcs) > 1:
                    raise ValueError("With a 4-piece set, at most one 2-piece slot can be required (use nested list for OR).")
                s1 = four_pcs
                s2 = two_pcs
                s3 = []
            else:
                if len(two_pcs) > 3:
                    raise ValueError("At most 3 two-piece sets can be required simultaneously.")
                s1 = [two_pcs[0]] if len(two_pcs) >= 1 else []
                s2 = [two_pcs[1]] if len(two_pcs) >= 2 else []
                s3 = [two_pcs[2]] if len(two_pcs) >= 3 else []
        else:
            groups: list[list[str]] = []
            for entry in sets:
                if isinstance(entry, str):
                    groups.append([catalog.resolve_set(entry)])
                elif isinstance(entry, list):
                    groups.append([catalog.resolve_set(str(x)) for x in entry])
                else:
                    raise ValueError(f"Invalid set specification: {entry!r}")
            while len(groups) < 3:
                groups.append([])
            if len(groups) > 3:
                raise ValueError("At most 3 set filter groups are supported.")
            s1, s2, s3 = groups[0], groups[1], groups[2]
    else:
        s1, s2, s3 = [], [], []

    # Determine Fribbels setFormat (mirrors app/js/lib/tabs/optimizerTab.js:getSetFormat)
    def has_4(lst: list[str]) -> bool:
        return any(SET_PIECES[s] == 4 for s in lst)

    def has_2(lst: list[str]) -> bool:
        return any(SET_PIECES[s] == 2 for s in lst)

    if not s1:
        if s2 or s3:
            raise ValueError("Invalid sets: fill set slots from first to last.")
        return [], [], [], 0

    if has_4(s1):
        if has_2(s1):
            raise ValueError("Invalid sets: first set group must be all 4-piece or all 2-piece sets.")
        if has_4(s2) or s3:
            raise ValueError("Invalid sets: with a 4-piece first set, only the second slot may hold 2-piece sets.")
        return s1, s2, [], (1 if s2 else 2)

    # First slot is 2-piece
    if has_4(s2) or has_4(s3):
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

    # ------------------------------------------------------------------
    # 1. fribbels_status
    # ------------------------------------------------------------------
    def status(self, *, auto_start: bool = False) -> dict[str, Any]:
        alive = self.backend.is_alive()
        launch_info: dict[str, Any] = {
            "running": alive,
            "reused": alive and not self.backend.is_managed_running,
            "managed_pid": self.backend._managed_proc.pid if self.backend.is_managed_running else None,
        }
        if not alive and auto_start:
            launch_info = self.backend.ensure_running(auto_start=True)
            alive = bool(launch_info.get("running"))

        loaded_heroes = 0
        loaded_items = 0
        opt_in_progress = False
        backend_unknown_heroes: list[str] = []
        if alive:
            try:
                opt_in_progress = self.backend.in_progress()
                backend_heroes = self.backend.get_all_heroes()
                loaded_heroes = len(backend_heroes)
                loaded_items = len(self.backend.get_all_items())
                known_names = set(self.catalog.hero_data.keys())
                backend_unknown_heroes = sorted(
                    {
                        str(h.get("name"))
                        for h in backend_heroes
                        if h.get("name") and str(h.get("name")) not in known_names
                    }
                )
            except BackendError:
                pass

        herodata_status = self._inspect_herodata_freshness(
            extra_unknown_heroes=backend_unknown_heroes,
        )

        autosave = self.config.default_autosave_path
        recent_saves: list[dict[str, Any]] = []
        if self.config.saves_dir.is_dir():
            try:
                json_files = [
                    p
                    for p in self.config.saves_dir.iterdir()
                    if p.is_file() and p.suffix.lower() == ".json"
                ]
                json_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                for p in json_files[:5]:
                    st = p.stat()
                    recent_saves.append(
                        {
                            "name": p.name,
                            "path": str(p),
                            "size_bytes": st.st_size,
                            "mtime": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )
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
            "loaded_data": {
                "heroes_count": loaded_heroes,
                "items_count": loaded_items,
            },
            "catalog": {
                "heroes_known": len(self.catalog.hero_data),
                "artifacts_known": len(self.catalog.artifact_data),
                "zh_translations": len(self.catalog.zh_translations),
                **herodata_status,
            },
        }

    def _inspect_herodata_freshness(
        self,
        *,
        extra_unknown_heroes: list[str] | None = None,
        now: dt.datetime | None = None,
        rules_path: str | None = None,
    ) -> dict[str, Any]:
        """Check local herodata.json age (threshold from gear_rules.json) and missing/unknown heroes."""
        stale_days = get_herodata_stale_days(rules_path=rules_path)
        herodata_path = self.config.data_dir / "cache" / "herodata.json"
        exists = herodata_path.is_file()
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=dt.timezone.utc)

        updated_at: str | None = None
        age_days: int | None = None
        stale = False
        warnings: list[str] = []

        if not exists:
            stale = True
            warnings.append(
                f"未找到本地英雄数据文件 {herodata_path}，请确认仓库 data/cache/herodata.json 完整或运行 "
                "python scripts/sync_upstream.py sync 同步上游数据。"
            )
        else:
            mtime_dt = dt.datetime.fromtimestamp(herodata_path.stat().st_mtime, tz=dt.timezone.utc)
            updated_at = mtime_dt.strftime("%Y-%m-%d")
            age_days = max(0, int((now_dt - mtime_dt).total_seconds() // 86400))
            if age_days > stale_days:
                stale = True
                warnings.append(
                    f"本地 herodata.json 距今已 {age_days} 天未更新（上次更新 {updated_at}，超过 {stale_days} 天阈值），"
                    "可能缺少最新上线英雄或技能修正；建议运行 python scripts/sync_upstream.py check 检查并同步上游数据。"
                )

        missing_heroes = sorted(set(self._last_unknown_heroes) | set(extra_unknown_heroes or []))
        if missing_heroes:
            stale = True
            preview = "、".join(missing_heroes[:8])
            more = f" 等共 {len(missing_heroes)} 名" if len(missing_heroes) > 8 else ""
            warnings.append(
                f"检测到存档中存在本地 herodata.json 未收录的新英雄（{preview}{more}）；"
                "建议运行 python scripts/sync_upstream.py sync 同步上游最新英雄数据。"
            )

        return {
            "herodata_path": str(herodata_path),
            "herodata_exists": exists,
            "herodata_updated_at": updated_at,
            "herodata_age_days": age_days,
            "herodata_stale": stale,
            "missing_heroes": missing_heroes,
            "warnings": warnings,
        }

    # ------------------------------------------------------------------
    # 2. fribbels_backup_save
    # ------------------------------------------------------------------
    def backup_save(
        self,
        *,
        save_path: str | None = None,
        backup_dir: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        src = Path(save_path).expanduser() if save_path else (self.current_save_path or self.config.default_autosave_path)
        if not src.is_file():
            raise FileNotFoundError(f"Save file not found for backup: {src}")

        dest_dir = Path(backup_dir).expanduser() if backup_dir else (src.parent / "backups")
        dest_dir.mkdir(parents=True, exist_ok=True)

        stamp = _utc_stamp()
        clean_label = "".join(c for c in (label or "") if c.isalnum() or c in ("-", "_"))[:32]
        suffix = f"-{clean_label}" if clean_label else ""
        base_name = f"{src.stem}-backup-{stamp}{suffix}{src.suffix or '.json'}"
        dest = dest_dir / base_name
        counter = 1
        while dest.exists():
            dest = dest_dir / f"{src.stem}-backup-{stamp}{suffix}-{counter}{src.suffix or '.json'}"
            counter += 1

        shutil.copy2(str(src), str(dest))
        return {
            "backed_up": True,
            "source_path": str(src.resolve()),
            "backup_path": str(dest.resolve()),
            "size_bytes": dest.stat().st_size,
            "sha256": _sha256_file(dest),
            "timestamp": stamp,
        }

    # ------------------------------------------------------------------
    # 3. fribbels_load_and_merge
    # ------------------------------------------------------------------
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

        actions: list[str] = []
        loaded_format = None

        # Step A: Load base save if requested (or default autosave if neither save_path nor merge_path given)
        if save_path is None and merge_path is None:
            if self.config.default_autosave_path.is_file():
                save_path = str(self.config.default_autosave_path)
            else:
                raise FileNotFoundError(
                    f"No save_path or merge_path provided, and default autosave not found at {self.config.default_autosave_path}"
                )

        if save_path is not None:
            sp = Path(save_path).expanduser()
            if not sp.is_file():
                raise FileNotFoundError(f"Save file not found: {sp}")
            raw = json.loads(sp.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or "items" not in raw:
                raise ValueError(f"Invalid Fribbels save JSON (missing 'items'): {sp}")

            items = augment_items(list(raw.get("items") or []))
            raw_heroes = list(raw.get("heroes") or [])
            known = set(self.catalog.hero_data.keys())
            self._last_unknown_heroes = sorted(
                {str(h.get("name")) for h in raw_heroes if h.get("name") and str(h.get("name")) not in known}
            )
            if is_live_export_payload(raw):
                loaded_format = "live_export"
                # Reset backend cleanly, then import live-export heroes + items via native mergeHeroes
                self.backend.set_heroes([])
                self.backend.set_items([])
                merge_heroes = build_merge_heroes(raw_heroes, self.catalog)
                self.backend.merge_heroes(items, merge_heroes, enhance_limit=enhance_limit, hero_filter=hero_filter)
                actions.append(f"loaded_live_export({sp.name}, filter={hero_filter})")
            else:
                loaded_format = "fribbels_save"
                # Keep only heroes known to current herodata catalog (mirrors saves.js:174-178)
                valid_heroes = [h for h in raw_heroes if h.get("name") in known]
                self.backend.set_items(items)
                self.backend.set_heroes(valid_heroes)
                actions.append(f"loaded_save({sp.name}, heroes={len(valid_heroes)}, items={len(items)})")
            self.current_save_path = sp.resolve()

        # Step B: Merge incoming live-export JSON preserving existing heroes & builds
        if merge_path is not None:
            mp = Path(merge_path).expanduser()
            if not mp.is_file():
                raise FileNotFoundError(f"Merge file not found: {mp}")
            raw_m = json.loads(mp.read_text(encoding="utf-8"))
            if not isinstance(raw_m, dict) or "items" not in raw_m:
                raise ValueError(f"Invalid merge JSON (missing 'items'): {mp}")
            m_items = augment_items(list(raw_m.get("items") or []))
            if merge_mode == "items":
                self.backend.merge_items(m_items, enhance_limit=enhance_limit)
                actions.append(f"merged_items({mp.name}, items={len(m_items)}, enhance>={enhance_limit})")
            else:
                raw_m_heroes = list(raw_m.get("heroes") or [])
                known = set(self.catalog.hero_data.keys())
                m_unknown = {str(h.get("name")) for h in raw_m_heroes if h.get("name") and str(h.get("name")) not in known}
                self._last_unknown_heroes = sorted(set(self._last_unknown_heroes) | m_unknown)
                m_heroes = build_merge_heroes(raw_m_heroes, self.catalog)
                self.backend.merge_heroes(m_items, m_heroes, enhance_limit=enhance_limit, hero_filter=hero_filter)
                actions.append(f"merged_heroes({mp.name}, heroes={len(m_heroes)}, filter={hero_filter})")

        all_heroes = self.backend.get_all_heroes()
        all_items = self.backend.get_all_items()
        conflict_check = verify_global_zero_conflicts(all_heroes, all_items)

        export_info = None
        if output_path:
            export_info = self._export_current_state(
                output_path=output_path,
                allow_overwrite_autosave=allow_overwrite_autosave,
                backup_before_write=backup_before_write,
                heroes=all_heroes,
                items=all_items,
            )

        return {
            "ok": True,
            "actions": actions,
            "detected_format": loaded_format,
            "heroes_count": len(all_heroes),
            "items_count": len(all_items),
            "equipped_heroes_count": sum(1 for h in all_heroes if len((h.get("equipment") or {})) == 6),
            "builds_preserved_count": sum(len(h.get("builds") or []) for h in all_heroes),
            "conflict_check": conflict_check,
            "export": export_info,
        }

    # ------------------------------------------------------------------
    # 4a. fribbels_query_heroes
    # ------------------------------------------------------------------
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
        if save_path:
            self.load_and_merge(save_path=save_path)
        else:
            self.backend.ensure_running(auto_start=True)

        heroes = self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats)
        attr_filter = self.catalog.resolve_attribute(attribute) if attribute else None
        role_filter = self.catalog.resolve_role(role) if role else None

        matched: list[dict[str, Any]] = []
        for h in heroes:
            name = str(h.get("name") or "")
            if query and not self.catalog.hero_matches_query(name, query):
                if str(h.get("id") or "") != query.strip():
                    continue
            if stars is not None and int(h.get("stars") or 0) != int(stars):
                continue
            if attr_filter and str(h.get("attribute") or "").lower() != attr_filter:
                continue
            if role_filter and str(h.get("role") or "").lower() != role_filter:
                continue
            equip = h.get("equipment") or {}
            equipped_pieces = len(equip) if isinstance(equip, dict) else 0
            if equipped_only and equipped_pieces < 6:
                continue
            if min_spd is not None and int(h.get("spd") or 0) < min_spd:
                continue
            if min_atk is not None and int(h.get("atk") or 0) < min_atk:
                continue
            if min_hp is not None and int(h.get("hp") or 0) < min_hp:
                continue
            if min_def is not None and int(h.get("def") or 0) < min_def:
                continue
            if min_cr is not None and int(h.get("cr") or 0) < min_cr:
                continue
            if min_cd is not None and int(h.get("cd") or 0) < min_cd:
                continue
            if min_eff is not None and int(h.get("eff") or 0) < min_eff:
                continue
            if min_res is not None and int(h.get("res") or 0) < min_res:
                continue
            if min_gs is not None and int(h.get("score") or 0) < min_gs:
                continue

            matched.append(self._format_hero_summary(h))

        sort_key = sort_by.lower().strip()
        if sort_key == "name":
            matched.sort(key=lambda x: x["name"])
        elif sort_key == "gs":
            matched.sort(key=lambda x: x["stats"]["score"], reverse=True)
        elif sort_key in ("atk", "hp", "def", "spd", "cr", "cd", "eff", "res", "ehp", "cp", "dmg", "mcdmg", "score", "bs"):
            matched.sort(key=lambda x: x["stats"].get(sort_key, 0), reverse=True)
        else:
            matched.sort(key=lambda x: (x["equipped_pieces"], x["stats"]["score"]), reverse=True)

        return {
            "total_heroes": len(heroes),
            "matched_count": len(matched),
            "use_reforge_stats": use_reforge_stats,
            "heroes": matched[: max(1, min(int(limit), 200))],
        }

    # ------------------------------------------------------------------
    # 4b. fribbels_query_items
    # ------------------------------------------------------------------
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
        if save_path:
            self.load_and_merge(save_path=save_path)
        else:
            self.backend.ensure_running(auto_start=True)

        items = self.backend.get_all_items()
        set_filter = self.catalog.resolve_set(set_name) if set_name else None
        gear_filter = self.catalog.resolve_gear(gear) if gear else None
        rank_filter = self.catalog.resolve_rank(rank) if rank else None
        main_filter = self.catalog.resolve_stat(main_stat) if main_stat else None
        sub_filter = self.catalog.resolve_stat(substat) if substat else None
        equipped_mode = equipped.lower().strip()
        if equipped_mode not in ("all", "true", "false", "equipped", "unequipped"):
            raise ValueError(f"Invalid equipped filter: {equipped!r}")

        matched: list[dict[str, Any]] = []
        set_dist: dict[str, int] = {}
        gear_dist: dict[str, int] = {}
        reforge_count = 0

        for it in items:
            if set_filter and it.get("set") != set_filter:
                continue
            if gear_filter and it.get("gear") != gear_filter:
                continue
            if rank_filter and it.get("rank") != rank_filter:
                continue
            if main_filter and (it.get("main") or {}).get("type") != main_filter:
                continue
            if sub_filter and not any(s.get("type") == sub_filter for s in (it.get("substats") or [])):
                continue
            lvl = int(it.get("level") or 0)
            enh = int(it.get("enhance") or 0)
            if min_level is not None and lvl < min_level:
                continue
            if max_level is not None and lvl > max_level:
                continue
            if min_enhance is not None and enh < min_enhance:
                continue
            if max_enhance is not None and enh > max_enhance:
                continue

            spd_val = int((it.get("augmentedStats") or {}).get("Speed") or 0)
            if min_spd is not None and spd_val < min_spd:
                continue
            if max_spd is not None and spd_val > max_spd:
                continue

            gs_val = int(it.get("reforgedWss" if use_reforged_gs else "wss") or 0)
            if min_gs is not None and gs_val < min_gs:
                continue
            if max_gs is not None and gs_val > max_gs:
                continue

            is_eq = bool(it.get("equippedById"))
            if equipped_mode in ("true", "equipped") and not is_eq:
                continue
            if equipped_mode in ("false", "unequipped") and is_eq:
                continue
            if equipped_by:
                eq_name = str(it.get("equippedByName") or "")
                if not eq_name or not self.catalog.hero_matches_query(eq_name, equipped_by):
                    continue
            if locked is not None and is_locked(it) != bool(locked):
                continue
            can_reforge_now = is_reforgeable_now(it)
            if reforgeable_only and not can_reforge_now:
                continue

            if can_reforge_now:
                reforge_count += 1
            s_zh = self.catalog.set_zh(str(it.get("set") or ""))
            g_zh = self.catalog.gear_zh(str(it.get("gear") or ""))
            set_dist[s_zh] = set_dist.get(s_zh, 0) + 1
            gear_dist[g_zh] = gear_dist.get(g_zh, 0) + 1
            matched.append(self._format_item_summary(it))

        sk = sort_by.lower().strip()
        if sk in ("spd", "speed"):
            matched.sort(key=lambda x: (x["speed"], x["reforged_gs"]), reverse=True)
        elif sk in ("reforged_gs", "reforgedwss"):
            matched.sort(key=lambda x: (x["reforged_gs"], x["speed"]), reverse=True)
        elif sk == "enhance":
            matched.sort(key=lambda x: (x["enhance"], x["gs"]), reverse=True)
        elif sk == "level":
            matched.sort(key=lambda x: (x["level"], x["gs"]), reverse=True)
        else:
            matched.sort(key=lambda x: (x["reforged_gs"] if use_reforged_gs else x["gs"], x["speed"]), reverse=True)

        return {
            "total_items": len(items),
            "matched_count": len(matched),
            "reforgeable_now_count": reforge_count,
            "by_set_zh": dict(sorted(set_dist.items(), key=lambda kv: kv[1], reverse=True)),
            "by_gear_zh": gear_dist,
            "items": matched[: max(1, min(int(limit), 200))],
        }

    # ------------------------------------------------------------------
    # 5. fribbels_optimize
    # ------------------------------------------------------------------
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
        if save_path:
            self.load_and_merge(save_path=save_path)
        else:
            self.backend.ensure_running(auto_start=True)

        if self.backend.in_progress():
            raise BackendError("An optimization is already running in backend.jar. Cancel or wait before retrying.")

        all_heroes = self.backend.get_all_heroes(use_reforge_stats=predict_reforges)
        target_hero = self._resolve_loaded_hero(hero, all_heroes)
        hero_id = str(target_hero["id"])

        hero_resp = self.backend.get_hero_by_id(hero_id, use_reforge_stats=predict_reforges)
        hero_obj = hero_resp.get("hero") or target_hero
        base_stats = hero_resp.get("baseStats")
        if not isinstance(base_stats, dict):
            raise BackendError(f"Backend did not return baseStats for hero {hero_obj.get('name')!r}.")

        s1, s2, s3, set_format = _compute_set_groups_and_format(sets, sets_one, sets_two, sets_three, self.catalog)
        excl_sets = [self.catalog.resolve_set(x) for x in (exclude_sets or [])]
        neck_f = [self.catalog.resolve_stat(x) for x in (necklace_mains or [])]
        ring_f = [self.catalog.resolve_stat(x) for x in (ring_mains or [])]
        boots_f = [self.catalog.resolve_stat(x) for x in (boots_mains or [])]

        # Resolve excluded hero IDs (for PvE protection etc.)
        excluded_hero_ids: set[str] = set()
        for eh in exclude_heroes or []:
            try:
                resolved_eh = self._resolve_loaded_hero(eh, all_heroes)
                excluded_hero_ids.add(str(resolved_eh["id"]))
            except ValueError:
                excluded_hero_ids.add(str(eh))
        excluded_item_set = {str(x) for x in (exclude_item_ids or [])}

        # Filter candidate items (mirrors app/js/lib/tabs/optimizerTab.js:applyItemFilters)
        all_items = self.backend.get_all_items()
        items = copy.deepcopy(all_items)

        if min_enhance > 0:
            items = [it for it in items if int(it.get("enhance") or 0) >= int(min_enhance)]
        if excl_sets:
            items = [it for it in items if it.get("set") not in excl_sets]
        if excluded_hero_ids:
            items = [it for it in items if (it.get("equippedById") not in excluded_hero_ids) or it.get("equippedById") == hero_id]
        if excluded_item_set:
            items = [it for it in items if str(it.get("id")) not in excluded_item_set]
        if set_format in (1, 5):
            allowed_sets = set(s1) | set(s2) | set(s3)
            items = [it for it in items if it.get("set") in allowed_sets]
        if not allow_equipped_items:
            items = [it for it in items if not it.get("equippedById") or it.get("equippedById") == hero_id]
        if not allow_locked_items:
            items = [it for it in items if not is_locked(it) or it.get("equippedById") == hero_id]
        if only_maxed_gear:
            items = [it for it in items if int(it.get("enhance") or 0) == 15 and not is_reforgeable_now(it)]
        if ordered_hero_priority:
            higher_ids: set[str] = set()
            for h in all_heroes:
                if str(h.get("id")) == hero_id:
                    break
                higher_ids.add(str(h.get("id")))
            items = [it for it in items if it.get("equippedById") not in higher_ids]
        if keep_current_items:
            eq_map = hero_obj.get("equipment") or {}
            for slot_item in eq_map.values():
                if isinstance(slot_item, dict) and slot_item.get("gear"):
                    g = slot_item["gear"]
                    items = [it for it in items if it.get("gear") != g or it.get("equippedById") == hero_id]

        if neck_f:
            items = [it for it in items if it.get("gear") != "Necklace" or (it.get("main") or {}).get("type") in neck_f]
        if ring_f:
            items = [it for it in items if it.get("gear") != "Ring" or (it.get("main") or {}).get("type") in ring_f]
        if boots_f:
            items = [it for it in items if it.get("gear") != "Boots" or (it.get("main") or {}).get("type") in boots_f]

        if min_item_gs is not None:
            items = [it for it in items if int(it.get("reforgedWss" if predict_reforges else "wss") or 0) >= int(min_item_gs)]
        if max_item_gs is not None:
            items = [it for it in items if int(it.get("reforgedWss" if predict_reforges else "wss") or 0) <= int(max_item_gs)]

        effective_predict_reforges = bool(predict_reforges or use_substat_mods)
        if effective_predict_reforges:
            augment_items(items)

        # Optional substat modification simulation
        if use_substat_mods:
            mo = mod_options or {}
            keep_raw = mo.get("keep_stats") or hero_obj.get("keepStats") or []
            discard_raw = mo.get("discard_stats") or hero_obj.get("discardStats") or []
            ignore_raw = mo.get("ignore_stats") or hero_obj.get("ignoreStats") or []
            keep_stats = [self.catalog.resolve_stat(s) for s in keep_raw]
            discard_stats = [self.catalog.resolve_stat(s) for s in discard_raw]
            ignore_stats = [self.catalog.resolve_stat(s) for s in ignore_raw]
            if not keep_stats:
                raise ValueError("use_substat_mods=True requires mod_options.keep_stats (or hero.keepStats).")
            items = apply_substat_mods(
                items,
                keep_stats=keep_stats,
                discard_stats=discard_stats,
                ignore_stats=ignore_stats,
                mod_grade=str(mo.get("mod_grade") or hero_obj.get("modGrade") or "greater"),
                roll_quality=float(mo.get("roll_quality") if mo.get("roll_quality") is not None else (hero_obj.get("rollQuality") or 50)),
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
                predict_reforges=effective_predict_reforges,
            )

        counts_by_slot = {slot: sum(1 for it in items if it.get("gear") == slot) for slot in GEAR_SLOTS}
        missing_slots = [f"{slot}({self.catalog.gear_zh(slot)})" for slot, cnt in counts_by_slot.items() if cnt == 0]
        if missing_slots:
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
                    "请增加 sets / 主属性 / min_item_gs 或设置 stat_priority + top_percent（如 30%）收敛搜索，或显式传 max_permutations=0 放开上限。"
                ),
                "results_count": 0,
                "builds": [],
            }

        # Build OptimizationRequest JSON payload matching com.fribbels.request.OptimizationRequest
        sort_col = sort_by.lower().strip()
        if sort_col == "gs":
            sort_col = "score"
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
            "inputPredictReforges": effective_predict_reforges,
            "inputSubstatMods": bool(use_substat_mods),
            "inputAllowLockedItems": bool(allow_locked_items),
            "inputAllowEquippedItems": bool(allow_equipped_items),
            "inputOrderedHeroPriority": bool(ordered_hero_priority),
            "inputKeepCurrentItems": bool(keep_current_items),
            "inputOnlyMaxedGear": bool(only_maxed_gear),
            "setFormat": set_format,
            "atk": int(base_stats.get("atk", 0) or 0),
            "hp": int(base_stats.get("hp", 0) or 0),
            "def": int(base_stats.get("def", 0) or 0),
            "cr": int(base_stats.get("cr", 0) or 0),
            "cd": int(base_stats.get("cd", 0) or 0),
            "eff": int(base_stats.get("eff", 0) or 0),
            "res": int(base_stats.get("res", 0) or 0),
            "spd": int(base_stats.get("spd", 0) or 0),
            "dac": int(base_stats.get("dac", 0) or 0),
            "artifactAttack": float(hero_obj.get("artifactAttack", 0) or 0),
            "artifactHealth": float(hero_obj.get("artifactHealth", 0) or 0),
            "artifactDefense": float(hero_obj.get("artifactDefense", 0) or 0),
        }

        # Apply user stat & rating limits
        limit_field_map = {
            "atk_min": "inputAtkMinLimit", "atk_max": "inputAtkMaxLimit",
            "hp_min": "inputHpMinLimit", "hp_max": "inputHpMaxLimit",
            "def_min": "inputDefMinLimit", "def_max": "inputDefMaxLimit",
            "spd_min": "inputSpdMinLimit", "spd_max": "inputSpdMaxLimit",
            "cr_min": "inputCrMinLimit", "cr_max": "inputCrMaxLimit",
            "cd_min": "inputCdMinLimit", "cd_max": "inputCdMaxLimit",
            "eff_min": "inputEffMinLimit", "eff_max": "inputEffMaxLimit",
            "res_min": "inputResMinLimit", "res_max": "inputResMaxLimit",
            "cp_min": "inputMinCpLimit", "cp_max": "inputMaxCpLimit",
            "ehp_min": "inputMinEhpLimit", "ehp_max": "inputMaxEhpLimit",
            "hpps_min": "inputMinHppsLimit", "hpps_max": "inputMaxHppsLimit",
            "ehpps_min": "inputMinEhppsLimit", "ehpps_max": "inputMaxEhppsLimit",
            "dmg_min": "inputMinDmgLimit", "dmg_max": "inputMaxDmgLimit",
            "dmgps_min": "inputMinDmgpsLimit", "dmgps_max": "inputMaxDmgpsLimit",
            "mcdmg_min": "inputMinMcdmgLimit", "mcdmg_max": "inputMaxMcdmgLimit",
            "mcdmgps_min": "inputMinMcdmgpsLimit", "mcdmgps_max": "inputMaxMcdmgpsLimit",
            "dmgh_min": "inputMinDmgHLimit", "dmgh_max": "inputMaxDmgHLimit",
            "dmgd_min": "inputMinDmgDLimit", "dmgd_max": "inputMaxDmgDLimit",
            "score_min": "inputMinScoreLimit", "score_max": "inputMaxScoreLimit",
            "gs_min": "inputMinScoreLimit", "gs_max": "inputMaxScoreLimit",
            "bs_min": "inputMinBSLimit", "bs_max": "inputMaxBSLimit",
            "upgrades_min": "inputMinUpgradesLimit", "upgrades_max": "inputMaxUpgradesLimit",
            "conversions_min": "inputMinConversionsLimit", "conversions_max": "inputMaxConversionsLimit",
            "eq_min": "inputMinEquippedLimit", "eq_max": "inputMaxEquippedLimit",
        }
        for k, v in (stat_limits or {}).items():
            if v is None:
                continue
            key_norm = str(k).lower().strip()
            if key_norm in limit_field_map:
                req_payload[limit_field_map[key_norm]] = int(v)
            elif k in limit_field_map.values():
                req_payload[k] = int(v)
            else:
                raise ValueError(f"Unknown stat_limits key: {k!r}")

        exec_id = self.backend.prepare_execution()
        req_payload["executionId"] = exec_id
        try:
            opt_res = self.backend.submit_optimization_request(req_payload)
            total_results = int(opt_res.get("results", 0) or 0)
            total_searched = int(opt_res.get("searched", 0) or 0)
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

        item_by_id = {str(it.get("id")): it for it in all_items}
        current_stats = {k: int(hero_obj.get(k) or 0) for k in STAT_DELTA_KEYS}

        formatted_builds: list[dict[str, Any]] = []
        for rank_idx, row in enumerate(raw_rows, start=1):
            row_stats = {k: int(row.get(k) or 0) for k in STAT_DELTA_KEYS}
            deltas = {k: row_stats[k] - current_stats[k] for k in STAT_DELTA_KEYS}
            row_item_ids = list(row.get("items") or [])
            pieces = []
            conflicts_with: list[dict[str, str]] = []
            for iid in row_item_ids:
                it = item_by_id.get(str(iid))
                if it:
                    eq_owner_id = it.get("equippedById")
                    eq_owner_name = it.get("equippedByName")
                    if eq_owner_id and str(eq_owner_id) != hero_id:
                        conflicts_with.append(
                            {
                                "item_id": str(iid),
                                "gear_zh": self.catalog.gear_zh(str(it.get("gear") or "")),
                                "owner": str(eq_owner_name or ""),
                                "owner_zh": self.catalog.hero_zh(eq_owner_name),
                            }
                        )
                    pieces.append(self._format_item_summary(it))
            active_sets = self.catalog.sets_array_to_names(row.get("sets"))
            formatted_builds.append(
                {
                    "rank": rank_idx,
                    "stats": row_stats,
                    "delta_vs_current": deltas,
                    "sets": active_sets,
                    "sets_zh": " + ".join(s["set_zh"] for s in active_sets) if active_sets else "散件",
                    "upgrades_needed": int(row.get("upgrades") or 0),
                    "conversions_needed": int(row.get("conversions") or 0),
                    "equipped_on_others_count": len(conflicts_with),
                    "conflicts_with": conflicts_with,
                    "item_ids": row_item_ids,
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
                "predict_reforges": effective_predict_reforges,
                "use_substat_mods": bool(use_substat_mods),
                "sort_by": sort_col,
                "sort_order": sort_dir,
            },
            "builds": formatted_builds,
        }

    # ------------------------------------------------------------------
    # 6. fribbels_apply_build
    # ------------------------------------------------------------------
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
            all_heroes = self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats)
            all_items = self.backend.get_all_items()
            conflict_check = verify_global_zero_conflicts(all_heroes, all_items)
            if not conflict_check["ok"]:
                raise ValueError(f"Refusing to export save with equipment conflicts: {conflict_check}")
            exp = self._export_current_state(
                output_path=target_out,
                allow_overwrite_autosave=allow_overwrite_autosave,
                backup_before_write=True,
                heroes=all_heroes,
                items=all_items,
            )
            return {"ok": True, "action": "export", "conflict_check": conflict_check, "export": exp}

        if act == "rollback":
            if not self._rollback_history:
                raise ValueError("No rollback snapshots available in current session.")
            snap = None
            if rollback_id:
                for s in reversed(self._rollback_history):
                    if s["rollback_id"] == rollback_id:
                        snap = s
                        break
                if snap is None:
                    raise ValueError(f"Rollback snapshot not found: {rollback_id!r}")
            elif hero:
                all_heroes = self.backend.get_all_heroes()
                h_obj = self._resolve_loaded_hero(hero, all_heroes)
                for s in reversed(self._rollback_history):
                    if s["hero_id"] == str(h_obj["id"]):
                        snap = s
                        break
                if snap is None:
                    raise ValueError(f"No rollback snapshot found for hero {hero!r}.")
            else:
                snap = self._rollback_history[-1]

            # Restore target hero & any affected previous owners cleanly
            affected_hero_ids = [snap["hero_id"]] + [o["hero_id"] for o in snap["affected_owners"]]
            for ahid in affected_hero_ids:
                self.backend.unequip_hero_by_id(ahid)
            if snap["previous_item_ids"]:
                self.backend.equip_items_on_hero(snap["hero_id"], snap["previous_item_ids"], use_reforge_stats=use_reforge_stats)
            for owner in snap["affected_owners"]:
                if owner["previous_item_ids"]:
                    self.backend.equip_items_on_hero(owner["hero_id"], owner["previous_item_ids"], use_reforge_stats=use_reforge_stats)

            all_heroes = self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats)
            all_items = self.backend.get_all_items()
            conflict_check = verify_global_zero_conflicts(all_heroes, all_items)
            restored_hero = next((h for h in all_heroes if str(h.get("id")) == snap["hero_id"]), None)
            exp = None
            if output_path:
                exp = self._export_current_state(
                    output_path=output_path,
                    allow_overwrite_autosave=allow_overwrite_autosave,
                    backup_before_write=True,
                    heroes=all_heroes,
                    items=all_items,
                )
            return {
                "ok": True,
                "action": "rollback",
                "rollback_id": snap["rollback_id"],
                "hero": self._format_hero_summary(restored_hero) if restored_hero else None,
                "conflict_check": conflict_check,
                "export": exp,
            }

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
                        "stats": {k: int(b.get(k) or 0) for k in STAT_DELTA_KEYS},
                        "sets": self.catalog.sets_array_to_names(b.get("sets")),
                    }
                    for b in builds
                ],
            }

        if act == "save_build":
            saved = self._save_current_hero_build(target_hero, name=build_name or f"存档-{_utc_stamp()}")
            return {
                "ok": True,
                "action": "save_build",
                "hero": self._format_hero_summary(target_hero),
                "saved_build": saved,
            }

        # act == "apply": Strict zero-conflict validation BEFORE touching state
        if not item_ids or len(item_ids) == 0:
            raise ValueError("apply requires non-empty 'item_ids' list.")
        norm_ids = [str(x) for x in item_ids]
        if len(set(norm_ids)) != len(norm_ids):
            raise ValueError(f"Duplicate item IDs in build: {norm_ids}")

        all_items = self.backend.get_all_items()
        item_by_id = {str(it.get("id")): it for it in all_items}

        missing = [iid for iid in norm_ids if iid not in item_by_id]
        if missing:
            raise ValueError(f"Item ID(s) not found in loaded inventory: {missing}")

        seen_slots: dict[str, str] = {}
        for iid in norm_ids:
            slot = str(item_by_id[iid].get("gear") or "")
            if slot in seen_slots:
                raise ValueError(
                    f"Duplicate gear slot {slot}({self.catalog.gear_zh(slot)}): items {seen_slots[slot]} and {iid}"
                )
            seen_slots[slot] = iid

        # Protected heroes set
        protected_ids: set[str] = set()
        for ph in protected_heroes or []:
            try:
                protected_ids.add(str(self._resolve_loaded_hero(ph, all_heroes)["id"]))
            except ValueError:
                protected_ids.add(str(ph))

        # Global conflict inspection
        conflicts: list[dict[str, Any]] = []
        affected_owner_ids: set[str] = set()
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
                f"全局零冲突校验拦截：有 {len(conflicts)} 件装备正被其他英雄穿戴（{summary}）。"
                f"如确认替换请显式传 allow_steal=True。"
            )
        protected_hits = [c for c in conflicts if c["protected"]]
        if protected_hits:
            names = ", ".join(sorted({c["current_owner_zh"] for c in protected_hits}))
            raise ValueError(f"受保护角色拦截：禁止拆取 {names} 的装备。")

        # Save previous build & rollback snapshot
        before_stats = {k: int(target_hero.get(k) or 0) for k in STAT_DELTA_KEYS}
        prev_eq = target_hero.get("equipment") or {}
        prev_item_ids = [str(it["id"]) for it in prev_eq.values() if isinstance(it, dict) and it.get("id")]

        saved_prev = None
        if save_previous_build and len(prev_item_ids) == 6:
            saved_prev = self._save_current_hero_build(target_hero, name=f"改动前-{_utc_stamp()}")

        hero_by_id = {str(h.get("id")): h for h in all_heroes}
        affected_owners_snap = []
        for oid in sorted(affected_owner_ids):
            oh = hero_by_id.get(oid)
            if oh:
                oeq = oh.get("equipment") or {}
                o_ids = [str(it["id"]) for it in oeq.values() if isinstance(it, dict) and it.get("id")]
                affected_owners_snap.append({"hero_id": oid, "hero_name": oh.get("name"), "previous_item_ids": o_ids})

        rb_id = f"rb-{_utc_stamp()}-{uuid.uuid4().hex[:6]}"
        self._rollback_history.append(
            {
                "rollback_id": rb_id,
                "hero_id": hero_id,
                "hero_name": target_hero.get("name"),
                "previous_item_ids": prev_item_ids,
                "applied_item_ids": norm_ids,
                "affected_owners": affected_owners_snap,
            }
        )

        # Apply cleanly: unequip target's old items not in new set, then equip new set
        self.backend.unequip_hero_by_id(hero_id)
        self.backend.equip_items_on_hero(hero_id, norm_ids, use_reforge_stats=use_reforge_stats)

        after_heroes = self.backend.get_all_heroes(use_reforge_stats=use_reforge_stats)
        after_items = self.backend.get_all_items()
        conflict_check = verify_global_zero_conflicts(after_heroes, after_items)
        if not conflict_check["ok"]:
            raise RuntimeError(f"Post-apply global conflict check failed: {conflict_check}")

        updated_hero = next(h for h in after_heroes if str(h.get("id")) == hero_id)
        if build_name and len(norm_ids) == 6:
            self._save_current_hero_build(updated_hero, name=build_name)

        after_stats = {k: int(updated_hero.get(k) or 0) for k in STAT_DELTA_KEYS}
        deltas = {k: after_stats[k] - before_stats[k] for k in STAT_DELTA_KEYS}

        exp = None
        if output_path:
            exp = self._export_current_state(
                output_path=output_path,
                allow_overwrite_autosave=allow_overwrite_autosave,
                backup_before_write=True,
                heroes=after_heroes,
                items=after_items,
            )

        return {
            "ok": True,
            "action": "apply",
            "rollback_id": rb_id,
            "hero": self._format_hero_summary(updated_hero),
            "before_stats": before_stats,
            "after_stats": after_stats,
            "delta_stats": deltas,
            "saved_previous_build": saved_prev,
            "stolen_from": conflicts,
            "conflict_check": conflict_check,
            "export": exp,
        }

    # ------------------------------------------------------------------
    # 7. fribbels_eval_enhance
    # ------------------------------------------------------------------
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
        extra_unknown_heroes: list[str] = []
        if save_path:
            sp = Path(save_path).expanduser()
            if not sp.is_file():
                raise FileNotFoundError(f"Save file not found: {sp}")
            raw = json.loads(sp.read_text(encoding="utf-8"))
            items = list(raw.get("items") or [])
            known = set(self.catalog.hero_data.keys())
            extra_unknown_heroes = sorted(
                {
                    str(h.get("name"))
                    for h in (raw.get("heroes") or [])
                    if isinstance(h, dict) and h.get("name") and str(h.get("name")) not in known
                }
            )
        else:
            self.backend.ensure_running(auto_start=True)
            items = self.backend.get_all_items()

        herodata_status = self._inspect_herodata_freshness(
            extra_unknown_heroes=extra_unknown_heroes,
            rules_path=rules_path,
        )

        return evaluate_enhance_and_reforge(
            items,
            self.catalog,
            min_level=min_level,
            min_enhance=min_enhance,
            max_enhance=max_enhance,
            top_n=top_n,
            include_equipped=include_equipped,
            target_gs_reforged=target_gs_reforged,
            herodata_status=herodata_status,
            rules_path=rules_path,
        )

    # ------------------------------------------------------------------
    # 8. fribbels_upstream
    # ------------------------------------------------------------------
    def upstream(self, *, fetch: bool = True) -> dict[str, Any]:
        from scripts.sync_upstream import check_upstream

        return check_upstream(fetch=fetch, repo_dir=self.config.repo_dir)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _resolve_loaded_hero(self, query: str, heroes: list[dict[str, Any]]) -> dict[str, Any]:
        q = query.strip()
        if not q:
            raise ValueError("Hero query cannot be empty.")

        # 1. Exact ID match
        for h in heroes:
            if str(h.get("id") or "") == q:
                return h

        # 2. Resolve canonical EN name via catalog (handles CN & EN exact/alias)
        canonical = self.catalog.resolve_hero_name(q)
        if canonical:
            for h in heroes:
                if str(h.get("name") or "") == canonical:
                    return h

        # 3. Direct substring match on loaded heroes (CN or EN)
        matches = [h for h in heroes if self.catalog.hero_matches_query(str(h.get("name") or ""), q)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            # Prefer exact zh/en match
            for h in matches:
                name = str(h.get("name") or "")
                if name.lower() == q.lower() or self.catalog.hero_zh(name) == q:
                    return h
            names = [f"{self.catalog.hero_zh(h.get('name'))}({h.get('name')})" for h in matches[:8]]
            raise ValueError(f"Ambiguous hero query {query!r}; matched: {', '.join(names)}")

        raise ValueError(
            f"Hero {query!r} not found in loaded save (loaded {len(heroes)} heroes; "
            f"catalog resolved={canonical!r})."
        )

    def _save_current_hero_build(self, hero_obj: dict[str, Any], *, name: str) -> dict[str, Any]:
        equip = hero_obj.get("equipment") or {}
        ordered_ids = [
            str(equip[slot]["id"])
            for slot in GEAR_SLOTS
            if slot in equip and isinstance(equip[slot], dict) and equip[slot].get("id")
        ]
        if len(ordered_ids) != 6:
            raise ValueError(
                f"Hero {self.catalog.hero_zh(hero_obj.get('name'))} only has {len(ordered_ids)}/6 items equipped; cannot save full build."
            )
        build_payload: dict[str, Any] = {
            "name": name,
            "items": ordered_ids,
            "sets": hero_obj.get("sets") or [0] * 24,
            "mods": [None] * 6,
            "property": "star",
        }
        for k in STAT_DELTA_KEYS:
            build_payload[k] = int(hero_obj.get(k) or 0)
        self.backend.add_build(str(hero_obj["id"]), build_payload)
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

        backup_info = None
        if dest.is_file() and backup_before_write:
            backup_info = self.backup_save(save_path=str(dest), label="pre-write")

        payload = {"heroes": heroes, "items": items}
        _atomic_write_json(dest, payload)
        return {
            "path": str(dest),
            "heroes_count": len(heroes),
            "items_count": len(items),
            "size_bytes": dest.stat().st_size,
            "backup_before_write": backup_info,
        }

    def _format_hero_summary(self, h: dict[str, Any]) -> dict[str, Any]:
        name = str(h.get("name") or "")
        equip = h.get("equipment") or {}
        eq_slots = {}
        if isinstance(equip, dict):
            for slot in GEAR_SLOTS:
                it = equip.get(slot)
                if isinstance(it, dict):
                    eq_slots[self.catalog.gear_zh(slot)] = {
                        "id": it.get("id"),
                        "set_zh": self.catalog.set_zh(str(it.get("set") or "")),
                        "enhance": int(it.get("enhance") or 0),
                        "level": int(it.get("level") or 0),
                        "gs": int(it.get("wss") or 0),
                        "reforged_gs": int(it.get("reforgedWss") or 0),
                    }
        hero_sets = self.catalog.sets_array_to_names(h.get("sets"))
        if not hero_sets and isinstance(equip, dict) and equip:
            counts: dict[str, int] = {}
            for slot in GEAR_SLOTS:
                it = equip.get(slot)
                if isinstance(it, dict) and it.get("set"):
                    sname = str(it["set"])
                    counts[sname] = counts.get(sname, 0) + 1
            for sname, cnt in counts.items():
                pieces = SET_PIECES.get(sname, 2)
                for _ in range(cnt // pieces):
                    hero_sets.append({"set": sname, "set_zh": self.catalog.set_zh(sname)})
        return {
            "id": h.get("id"),
            "name": name,
            "name_zh": self.catalog.hero_zh(name),
            "stars": int(h.get("stars") or 0),
            "rarity": int(h.get("rarity") or 0),
            "attribute": h.get("attribute"),
            "attribute_zh": self.catalog.attribute_zh(h.get("attribute")),
            "role": h.get("role"),
            "role_zh": self.catalog.role_zh(h.get("role")),
            "artifact": h.get("artifactName"),
            "artifact_zh": self.catalog.artifact_zh(h.get("artifactName")),
            "artifact_level": h.get("artifactLevel"),
            "equipped_pieces": len(eq_slots),
            "sets": hero_sets,
            "sets_zh": " + ".join(s["set_zh"] for s in hero_sets) if hero_sets else "散件",
            "stats": {k: int(h.get(k) or 0) for k in STAT_DELTA_KEYS},
            "builds_count": len(h.get("builds") or []),
            "equipment": eq_slots,
        }

    def _format_item_summary(self, it: dict[str, Any]) -> dict[str, Any]:
        gear = str(it.get("gear") or "")
        set_en = str(it.get("set") or "")
        rank = str(it.get("rank") or "")
        main = it.get("main") or {}
        main_type = str(main.get("type") or "")
        eq_by = it.get("equippedByName")
        subs = []
        for s in it.get("substats") or []:
            st = str(s.get("type") or "")
            val = s.get("value", 0)
            suffix = "%" if "Percent" in st else ""
            subs.append(f"{self.catalog.stat_zh(st)}+{val}{suffix}")
        return {
            "id": it.get("id"),
            "gear": gear,
            "gear_zh": self.catalog.gear_zh(gear),
            "set": set_en,
            "set_zh": self.catalog.set_zh(set_en),
            "rank": rank,
            "rank_zh": self.catalog.rank_zh(rank),
            "level": int(it.get("level") or 0),
            "enhance": int(it.get("enhance") or 0),
            "main_stat": main_type,
            "main_stat_zh": f"{self.catalog.stat_zh(main_type)} {main.get('value', 0)}",
            "substats_zh": subs,
            "speed": int((it.get("augmentedStats") or {}).get("Speed") or 0),
            "gs": int(it.get("wss") or 0),
            "reforged_gs": int(it.get("reforgedWss") or 0),
            "reforgeable_now": is_reforgeable_now(it),
            "locked": is_locked(it),
            "storage": bool(it.get("storage", False)),
            "equipped_by": eq_by,
            "equipped_by_zh": self.catalog.hero_zh(eq_by) if eq_by else None,
        }
