"""Offline unit tests for Fribbels local MCP, CLI, guardrails, evaluator, and upstream sync.

Runs with zero external dependencies and without launching Java or touching user saves.
"""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from local_mcp.augmenter import (
    augment_item,
    is_live_export_payload,
    is_reforgeable,
    is_reforgeable_now,
    resolve_effective_level,
)
from local_mcp.cli import main as cli_main
from local_mcp.config import ROOT_DIR, RuntimeConfig
from local_mcp.evaluator import (
    GAME_BASELINE,
    RULE_VERSION,
    _detect_material,
    build_account_profile,
    estimate_ingame_es,
    evaluate_enhance_and_reforge,
    evaluate_piece,
    is_locked,
    load_gear_rules,
    recommend_mod_gem,
)
from local_mcp.i18n import GEAR_SLOTS, GameCatalog
from local_mcp.mcp_server import TOOLS, StdioMcpServer
from local_mcp.service import FribbelsService, _compute_set_groups_and_format, verify_global_zero_conflicts
from scripts.sync_upstream import categorize_upstream_files, check_upstream


def _make_item(
    item_id: str,
    *,
    gear: str,
    set_name: str = "SpeedSet",
    rank: str = "Epic",
    level: int = 85,
    enhance: int = 15,
    main_type: str = "Attack",
    main_val: int = 500,
    substats: list[dict[str, Any]] | None = None,
    equipped_by_id: str | None = None,
    equipped_by_name: str | None = None,
    locked: bool = False,
    code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": item_id,
        "ingameId": item_id,
        "ingameEquippedId": "undefined",
        "gear": gear,
        "set": set_name,
        "rank": rank,
        "level": level,
        "enhance": enhance,
        "main": {"type": main_type, "value": main_val},
        "substats": substats
        or [
            {"type": "Speed", "value": 12, "rolls": 3},
            {"type": "CriticalHitChancePercent", "value": 12, "rolls": 3},
            {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
            {"type": "AttackPercent", "value": 8, "rolls": 1},
        ],
        "equippedById": equipped_by_id,
        "equippedByName": equipped_by_name,
        "locked": locked,
    }
    if code is not None:
        raw["code"] = code
    if extra:
        raw.update(extra)
    return augment_item(raw)


class FakeBackendClient:
    """In-memory fake of FribbelsBackendClient for deterministic offline testing."""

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

    def get_hero_by_id(self, hero_id: str, *, use_reforge_stats: bool = False) -> dict[str, Any]:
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

    def equip_items_on_hero(self, hero_id: str, item_ids: list[str], *, use_reforge_stats: bool = False) -> dict[str, Any]:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero.setdefault("equipment", {})
        for iid in item_ids:
            item = next(it for it in self._items if it["id"] == iid)
            prev_owner = item.get("equippedById")
            if prev_owner and prev_owner != hero_id:
                old_h = next((h for h in self._heroes if h["id"] == prev_owner), None)
                if old_h:
                    old_h.get("equipment", {}).pop(item["gear"], None)
            item["equippedById"] = hero_id
            item["equippedByName"] = hero["name"]
            hero["equipment"][item["gear"]] = copy.deepcopy(item)
        hero["score"] = sum(int(it.get("wss") or 0) for it in hero["equipment"].values())
        return {"hero": copy.deepcopy(hero)}

    def add_build(self, hero_id: str, build: dict[str, Any]) -> None:
        hero = next(h for h in self._heroes if h["id"] == hero_id)
        hero.setdefault("builds", []).append(copy.deepcopy(build))
        self.builds_added.append((hero_id, copy.deepcopy(build)))


class TestOfflineMcpAndLogic(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.catalog = GameCatalog(ROOT_DIR / "data")

        # Build two heroes (A & B) with 6 equipped items each + 6 spare unequipped items
        self.items_a = [
            _make_item(f"a-{slot}", gear=slot, equipped_by_id="hero-a", equipped_by_name="Adventurer Ras")
            for slot in GEAR_SLOTS
        ]
        self.items_b = [
            _make_item(f"b-{slot}", gear=slot, set_name="CounterSet", equipped_by_id="hero-b", equipped_by_name="New Moon Luna")
            for slot in GEAR_SLOTS
        ]
        self.items_spare = [
            _make_item(
                f"s-{slot}",
                gear=slot,
                set_name="SpeedSet" if slot != "Ring" and slot != "Boots" else "PenetrationSet",
                substats=[
                    {"type": "Speed", "value": 16, "rolls": 4},
                    {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                    {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                ],
            )
            for slot in GEAR_SLOTS
        ]
        self.heroes = [
            {
                "id": "hero-a",
                "name": "Adventurer Ras",
                "stars": 6,
                "rarity": 3,
                "attribute": "fire",
                "role": "knight",
                "spd": 220,
                "hp": 22000,
                "def": 1500,
                "atk": 1400,
                "score": 380,
                "sets": [0] * 24,
                "equipment": {it["gear"]: copy.deepcopy(it) for it in self.items_a},
                "builds": [],
            },
            {
                "id": "hero-b",
                "name": "New Moon Luna",
                "stars": 6,
                "rarity": 5,
                "attribute": "light",
                "role": "mage",
                "spd": 280,
                "hp": 15000,
                "def": 1200,
                "atk": 2500,
                "score": 410,
                "sets": [0] * 24,
                "equipment": {it["gear"]: copy.deepcopy(it) for it in self.items_b},
                "builds": [],
            },
        ]
        self.fake_backend = FakeBackendClient(self.heroes, self.items_a + self.items_b + self.items_spare)
        self.cfg = RuntimeConfig.from_env(saves_dir=self.tmp_path)
        self.service = FribbelsService(self.cfg, catalog=self.catalog, backend=self.fake_backend)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_mcp_stdio_handshake_and_tools_list(self) -> None:
        server = StdioMcpServer(self.service)
        req_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fribbels_status", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "fribbels_optimize", "arguments": {"unknown_arg": 1}}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "unknown/method"}),
        ]
        stdin = io.StringIO("\n".join(req_lines) + "\n")
        stdout = io.StringIO()
        server.serve(stdin=stdin, stdout=stdout)

        replies = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
        # Notification emits no reply -> 6 replies
        self.assertEqual(len(replies), 6)

        # initialize
        self.assertEqual(replies[0]["id"], 1)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "fribbels-e7-optimizer")

        # ping
        self.assertEqual(replies[1]["result"], {})

        # tools/list exposes all 9 required tools
        listed = {t["name"] for t in replies[2]["result"]["tools"]}
        expected = {
            "fribbels_status",
            "fribbels_backup_save",
            "fribbels_load_and_merge",
            "fribbels_query_heroes",
            "fribbels_query_items",
            "fribbels_optimize",
            "fribbels_apply_build",
            "fribbels_eval_enhance",
            "fribbels_upstream",
        }
        self.assertEqual(listed, expected)
        self.assertEqual(len(TOOLS), 9)

        # tools/call success
        self.assertFalse(replies[3]["result"]["isError"])
        status_payload = json.loads(replies[3]["result"]["content"][0]["text"])
        self.assertTrue(status_payload["backend"]["running"])
        self.assertEqual(status_payload["loaded_data"]["heroes_count"], 2)

        # tools/call parameter validation error
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertIn("Unknown argument", replies[4]["result"]["content"][0]["text"])

        # unknown method JSON-RPC -32601
        self.assertEqual(replies[5]["error"]["code"], -32601)

    def test_i18n_and_set_format_resolution(self) -> None:
        self.assertEqual(self.catalog.hero_zh("New Moon Luna"), "新月露娜")
        self.assertEqual(self.catalog.resolve_hero_name("新月露娜"), "New Moon Luna")
        self.assertEqual(self.catalog.resolve_set("速度套"), "SpeedSet")
        self.assertEqual(self.catalog.resolve_set("爆伤套"), "DestructionSet")
        self.assertEqual(self.catalog.resolve_gear("鞋子"), "Boots")
        self.assertEqual(self.catalog.resolve_stat("暴击率"), "CriticalHitChancePercent")

        # 2pc + 4pc passed in reverse order -> auto-sorted to [4pc][2pc][] setFormat=1
        s1, s2, s3, fmt = _compute_set_groups_and_format(["穿透套", "速度套"], None, None, None, self.catalog)
        self.assertEqual((s1, s2, s3, fmt), (["SpeedSet"], ["PenetrationSet"], [], 1))

        # 2pc + 2pc + 2pc -> setFormat=5
        s1, s2, s3, fmt = _compute_set_groups_and_format(["免疫套", "穿透套", "暴击套"], None, None, None, self.catalog)
        self.assertEqual(fmt, 5)
        self.assertEqual((s1, s2, s3), (["ImmunitySet"], ["PenetrationSet"], ["CriticalSet"]))

    def test_zero_conflict_apply_steal_protection_and_rollback(self) -> None:
        # 1) Attempting to equip hero-b's items onto hero-a without allow_steal MUST fail
        with self.assertRaisesRegex(ValueError, "全局零冲突校验拦截"):
            self.service.apply_build(
                action="apply",
                hero="冒险家拉斯",
                item_ids=[f"b-{slot}" for slot in GEAR_SLOTS],
                allow_steal=False,
            )

        # 2) Duplicate slot MUST fail
        with self.assertRaisesRegex(ValueError, "Duplicate gear slot"):
            self.service.apply_build(
                action="apply",
                hero="冒险家拉斯",
                item_ids=["s-Weapon", "a-Weapon"],
            )

        # 3) Protected hero MUST block even when allow_steal=True
        with self.assertRaisesRegex(ValueError, "受保护角色拦截"):
            self.service.apply_build(
                action="apply",
                hero="冒险家拉斯",
                item_ids=[f"b-{slot}" for slot in GEAR_SLOTS],
                allow_steal=True,
                protected_heroes=["新月露娜"],
            )

        # 4) Clean apply using unequipped spare items -> saves previous build, passes global zero-conflict
        export_path = self.tmp_path / "plan-out.json"
        res = self.service.apply_build(
            action="apply",
            hero="冒险家拉斯",
            item_ids=[f"s-{slot}" for slot in GEAR_SLOTS],
            build_name="新高速方案",
            output_path=str(export_path),
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["conflict_check"]["ok"])
        self.assertIsNotNone(res["saved_previous_build"])
        self.assertTrue(export_path.is_file())
        self.assertEqual(res["hero"]["equipment"]["武器"]["id"], "s-Weapon")

        # Verify autosave.json overwrite is refused unless explicitly allowed
        autosave_path = self.tmp_path / "autosave.json"
        autosave_path.write_text('{"heroes":[],"items":[]}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Refusing to overwrite autosave.json"):
            self.service.apply_build(action="export", output_path=str(autosave_path), allow_overwrite_autosave=False)

        # 5) Rollback restores original hero-a equipment with zero conflicts
        rb = self.service.apply_build(action="rollback", hero="冒险家拉斯")
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["conflict_check"]["ok"])
        self.assertEqual(rb["hero"]["equipment"]["武器"]["id"], "a-Weapon")

        # 6) Verify verify_global_zero_conflicts detects injected duplicate item
        bad_heroes = copy.deepcopy(self.fake_backend.get_all_heroes())
        bad_heroes[1]["equipment"]["Weapon"] = copy.deepcopy(bad_heroes[0]["equipment"]["Weapon"])
        check = verify_global_zero_conflicts(bad_heroes, self.fake_backend.get_all_items())
        self.assertFalse(check["ok"])
        self.assertEqual(check["duplicate_count"], 1)

    def test_immutable_backup_save(self) -> None:
        src = self.tmp_path / "autosave.json"
        src.write_text('{"heroes":[],"items":[]}', encoding="utf-8")
        b1 = self.service.backup_save(save_path=str(src), label="test")
        b2 = self.service.backup_save(save_path=str(src), label="test")
        self.assertTrue(Path(b1["backup_path"]).is_file())
        self.assertTrue(Path(b2["backup_path"]).is_file())
        self.assertNotEqual(b1["backup_path"], b2["backup_path"])
        self.assertEqual(b1["sha256"], b2["sha256"])

    def test_enhance_and_reforge_evaluator(self) -> None:
        sample_items = [
            # Great Epic +0 4-speed SpeedSet weapon (both high GS & S-tier speed chase)
            _make_item(
                "enh-good-spd",
                gear="Weapon",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                ],
            ),
            # Bad +9 flat-main ring -> stop loss
            _make_item(
                "enh-stoploss",
                gear="Ring",
                set_name="HitSet",
                rank="Heroic",
                level=85,
                enhance=9,
                main_type="Attack",
                main_val=200,
                substats=[
                    {"type": "Health", "value": 150, "rolls": 2},
                    {"type": "Defense", "value": 25, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 8, "rolls": 2},
                ],
            ),
            # Lv85+15 reforgeable high-speed boots
            _make_item(
                "reforge-top",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=15,
                main_type="Speed",
                main_val=40,
                substats=[
                    {"type": "AttackPercent", "value": 24, "rolls": 3},
                    {"type": "CriticalHitChancePercent", "value": 14, "rolls": 3},
                    {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                ],
                equipped_by_id="hero-b",
                equipped_by_name="New Moon Luna",
            ),
        ]
        report = evaluate_enhance_and_reforge(sample_items, self.catalog)
        self.assertEqual(report["summary"]["reforgeable_lv85_plus15"], 1)
        self.assertEqual(report["reforge_top"][0]["id"], "reforge-top")
        self.assertEqual(report["enhance_speed_top"][0]["id"], "enh-good-spd")
        self.assertEqual(report["enhance_speed_top"][0]["tier"], "S级赌速胚子")
        self.assertEqual(report["enhance_normal_top"][0]["id"], "enh-good-spd")
        self.assertTrue(any(x["id"] == "enh-stoploss" for x in report["enhance_stoploss_top"]))

    def test_evaluator_level_rank_gates_and_esh1_lv78_correction(self) -> None:
        # 1) esh1_* Lv56 Origin gift gear -> corrected to Lv78
        esh_items = [
            _make_item("esh-boots", gear="Boots", level=56, enhance=15, main_type="Speed", main_val=40, code="esh1_b"),
            _make_item("esh-ring", gear="Ring", level=56, enhance=15, main_type="AttackPercent", main_val=60, code="esh1_r"),
            _make_item("esh-wpn", gear="Weapon", level=56, enhance=15, main_type="Attack", main_val=475, code="esh1_w"),
            _make_item("esh-arm", gear="Armor", level=56, enhance=15, main_type="Defense", main_val=285, code="esh1_a"),
            _make_item("esh-hlm", gear="Helmet", level=56, enhance=15, main_type="Health", main_val=2565, code="esh1_h"),
            # +0 esh1_* with no 4-speed -> corrected to Lv78 and strictly stopped (never in normal top)
            _make_item(
                "esh-plus0",
                gear="Weapon",
                level=56,
                enhance=0,
                main_type="Attack",
                main_val=475,
                code="esh1_w",
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                ],
            ),
        ]
        for it in esh_items:
            eff_lv, corrected = resolve_effective_level(it)
            self.assertEqual(eff_lv, 78)
            self.assertTrue(corrected)
        # In-game ES for corrected Lv78 should be higher than raw Lv56
        self.assertGreater(estimate_ingame_es(esh_items[0], 78), estimate_ingame_es(esh_items[0], 56))

        # 2) Lv70 Rare (blue) gear -> immediate stoploss even with min_level=85
        lv70_blue = _make_item(
            "lv70-blue",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Rare",
            level=70,
            enhance=0,
            substats=[
                {"type": "Speed", "value": 4, "rolls": 1},
                {"type": "AttackPercent", "value": 7, "rolls": 1},
            ],
        )
        # 3) <=Lv84 +0 Epic 4-speed non-Boots -> allowed ONLY in speed track, never normal track
        lv78_4spd = _make_item(
            "lv78-4spd",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=78,
            enhance=0,
            main_type="Health",
            main_val=500,
            substats=[
                {"type": "Speed", "value": 4, "rolls": 1},
                {"type": "AttackPercent", "value": 7, "rolls": 1},
                {"type": "CriticalHitChancePercent", "value": 4, "rolls": 1},
                {"type": "CriticalHitDamagePercent", "value": 6, "rolls": 1},
            ],
        )
        # 4) Lv88 Heroic (purple) gear -> quality checked BEFORE level (uses Heroic +0>=22, NOT Epic Lv88 +0>=29)
        lv88_purple = _make_item(
            "lv88-purple",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Heroic",
            level=88,
            enhance=0,
            substats=[
                {"type": "AttackPercent", "value": 6, "rolls": 1},
                {"type": "CriticalHitChancePercent", "value": 4, "rolls": 1},
                {"type": "CriticalHitDamagePercent", "value": 5, "rolls": 1},
            ],
        )

        report = evaluate_enhance_and_reforge(esh_items + [lv70_blue, lv78_4spd, lv88_purple], self.catalog, top_n=50)
        self.assertEqual(report["summary"]["esh1_lv78_corrected_count"], len(esh_items))

        normal_ids = {x["id"] for x in report["enhance_normal_top"]}
        speed_ids = {x["id"] for x in report["enhance_speed_top"]}
        stop_ids = {x["id"] for x in report["enhance_stoploss_top"]}

        self.assertIn("lv70-blue", stop_ids)
        self.assertNotIn("lv70-blue", normal_ids)
        self.assertNotIn("lv70-blue", speed_ids)

        self.assertIn("esh-plus0", stop_ids)
        self.assertNotIn("esh-plus0", normal_ids)
        esh_sl = next(x for x in report["enhance_stoploss_top"] if x["id"] == "esh-plus0")
        self.assertEqual(esh_sl["level"], 78)
        self.assertTrue(esh_sl["level_corrected"])

        self.assertIn("lv78-4spd", speed_ids)
        self.assertNotIn("lv78-4spd", normal_ids)

        self.assertIn("lv88-purple", normal_ids)
        lv88_p = next(x for x in report["enhance_normal_top"] if x["id"] == "lv88-purple")
        self.assertEqual(lv88_p["es_threshold_green"], 22)

    def test_evaluator_boots_never_speed_gamble_and_speed_track_rules(self) -> None:
        items = [
            # Non-speed-main boots with 4 speed substat -> MUST NEVER enter speed track
            _make_item(
                "atk-boots-4spd",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="AttackPercent",
                main_val=12,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                ],
            ),
            # 85 Heroic 3-speed Weapon -> ALLOWED in speed track
            _make_item(
                "purple-wpn-3spd",
                gear="Weapon",
                set_name="CriticalSet",
                rank="Heroic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "AttackPercent", "value": 5, "rolls": 1},
                    {"type": "Health", "value": 120, "rolls": 1},
                ],
            ),
            # 85 Heroic 3-speed Helmet -> ALLOWED in speed track
            _make_item(
                "purple-helm-3spd",
                gear="Helmet",
                set_name="HitSet",
                rank="Heroic",
                level=85,
                enhance=0,
                main_type="Health",
                main_val=540,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "Defense", "value": 25, "rolls": 1},
                    {"type": "Health", "value": 120, "rolls": 1},
                ],
            ),
            # 85 Heroic 3-speed Armor -> NOT allowed (non-Weapon/Helmet purple requires 4 spd)
            _make_item(
                "purple-armor-3spd",
                gear="Armor",
                set_name="HitSet",
                rank="Heroic",
                level=85,
                enhance=0,
                main_type="Defense",
                main_val=60,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "Defense", "value": 25, "rolls": 1},
                    {"type": "Health", "value": 120, "rolls": 1},
                ],
            ),
            # 85 SpeedSet Epic +12 with 12 speed -> kept for +15 chase (16-20 spd potential)
            _make_item(
                "spdset-epic-12-12spd",
                gear="Armor",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=12,
                main_type="Defense",
                main_val=240,
                substats=[
                    {"type": "Speed", "value": 12, "rolls": 4},
                    {"type": "Health", "value": 180, "rolls": 1},
                    {"type": "Defense", "value": 30, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 12, "rolls": 2},
                ],
            ),
            # Flat-main ring at +9 with 11 speed -> NEVER stop-loss, force max + reforge
            _make_item(
                "flat-ring-9-11spd",
                gear="Ring",
                set_name="HitSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Attack",
                main_val=360,
                substats=[
                    {"type": "Speed", "value": 11, "rolls": 3},
                    {"type": "Health", "value": 180, "rolls": 1},
                    {"type": "Defense", "value": 30, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 12, "rolls": 2},
                ],
            ),
            # Flat-main ring at +3 with 4 speed (no speed roll) -> stop-loss
            _make_item(
                "flat-ring-3-4spd-miss",
                gear="Ring",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=3,
                main_type="Health",
                main_val=900,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "AttackPercent", "value": 14, "rolls": 2},
                    {"type": "Defense", "value": 30, "rolls": 1},
                    {"type": "HealthPercent", "value": 6, "rolls": 1},
                ],
            ),
        ]
        report = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        speed_by_id = {x["id"]: x for x in report["enhance_speed_top"]}
        stop_ids = {x["id"] for x in report["enhance_stoploss_top"]}

        self.assertNotIn("atk-boots-4spd", speed_by_id)
        self.assertIn("purple-wpn-3spd", speed_by_id)
        self.assertIn("purple-helm-3spd", speed_by_id)
        self.assertNotIn("purple-armor-3spd", speed_by_id)
        self.assertIn("spdset-epic-12-12spd", speed_by_id)
        self.assertNotIn("spdset-epic-12-12spd", stop_ids)
        self.assertIn("flat-ring-9-11spd", speed_by_id)
        self.assertEqual(speed_by_id["flat-ring-9-11spd"]["action"], "直接拉满并重铸")
        self.assertNotIn("flat-ring-9-11spd", stop_ids)
        self.assertNotIn("flat-ring-3-4spd-miss", speed_by_id)
        self.assertIn("flat-ring-3-4spd-miss", stop_ids)

    def test_evaluator_set_conflicts_new_sets_eff_res_and_flats(self) -> None:
        # 6 new sets CN/EN resolution check
        for zh_name, expected_en in (
            ("全力套", "FervorSet"),
            ("弱化套", "WeakeningSet"),
            ("逆转套", "ReversalSet"),
            ("反制套", "RiposteSet"),
            ("复仇套", "RevengeSet"),
            ("夹攻套", "UnitySet"),
        ):
            self.assertEqual(self.catalog.resolve_set(zh_name), expected_en)
            self.assertEqual(self.catalog.set_zh(expected_en), zh_name)

        items = [
            # TorrentSet HP% ring (no 4-spd) -> hard conflict stop-loss
            _make_item(
                "torrent-hp-ring",
                gear="Ring",
                set_name="TorrentSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="HealthPercent",
                main_val=12,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "DefensePercent", "value": 8, "rolls": 1},
                ],
            ),
            # FervorSet (全力套) Res% ring (no 4-spd) -> hard conflict stop-loss
            _make_item(
                "fervor-res-ring",
                gear="Ring",
                set_name="FervorSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="EffectResistancePercent",
                main_val=12,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                ],
            ),
            # +0 Speed-main boots with HP%+Def%+Eff%+Res% -> MUST NOT be vetoed at +0
            _make_item(
                "spd-boots-eff-res-0",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="Speed",
                main_val=8,
                substats=[
                    {"type": "HealthPercent", "value": 6, "rolls": 1},
                    {"type": "DefensePercent", "value": 6, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 6, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 6, "rolls": 1},
                ],
            ),
            # +6 gear where BOTH Eff% and Res% rolled (rolls>=2) -> split stoploss
            _make_item(
                "eff-res-split-6",
                gear="Armor",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=6,
                main_type="Defense",
                main_val=150,
                substats=[
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                    {"type": "DefensePercent", "value": 7, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 14, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 14, "rolls": 2},
                ],
            ),
            # 85 Epic +0 with 1 flat stat, other 3 synergized, ES >= 28 -> pass
            _make_item(
                "one-flat-pass",
                gear="Weapon",
                set_name="ReversalSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "Health", "value": 180, "rolls": 1},
                ],
            ),
            # 85 Epic +0 with 2 flat stats and no speed -> stop-loss
            _make_item(
                "two-flat-stop",
                gear="Weapon",
                set_name="RiposteSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "Health", "value": 190, "rolls": 1},
                    {"type": "Attack", "value": 45, "rolls": 1},
                ],
            ),
        ]
        report = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        normal_ids = {x["id"] for x in report["enhance_normal_top"]}
        stop_by_id = {x["id"]: x for x in report["enhance_stoploss_top"]}

        self.assertIn("torrent-hp-ring", stop_by_id)
        self.assertNotIn("torrent-hp-ring", normal_ids)
        self.assertIn("fervor-res-ring", stop_by_id)
        self.assertNotIn("fervor-res-ring", normal_ids)

        self.assertIn("spd-boots-eff-res-0", normal_ids)
        self.assertNotIn("spd-boots-eff-res-0", stop_by_id)

        self.assertIn("eff-res-split-6", stop_by_id)
        self.assertEqual(stop_by_id["eff-res-split-6"]["stoploss_type"], "命抗双向分叉")

        self.assertIn("one-flat-pass", normal_ids)
        self.assertIn("two-flat-stop", stop_by_id)

    def test_evaluator_k1_k8_gates_and_reforge_low_gs_filter(self) -> None:
        items = [
            # K3 low-ES trash (+9 ES=48 < 56 yellow) with HP%=18% -> MUST NOT trigger K3
            _make_item(
                "k3-low-es-trash",
                gear="Helmet",
                set_name="HealthSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Health",
                main_val=1800,
                substats=[
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "AttackPercent", "value": 4, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 4, "rolls": 1},
                    {"type": "Attack", "value": 50, "rolls": 2},
                ],
            ),
            # K3 incompatible set/main (RageSet Atk% ring, +9 ES=56.4 >= 56, HP%=18%) -> MUST NOT trigger K3
            _make_item(
                "k3-bad-set-main",
                gear="Ring",
                set_name="RageSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="AttackPercent",
                main_val=40,
                substats=[
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "CriticalHitChancePercent", "value": 6, "rolls": 2},
                    {"type": "CriticalHitDamagePercent", "value": 6, "rolls": 1},
                    {"type": "DefensePercent", "value": 6, "rolls": 1},
                ],
            ),
            # Valid K3 (HealthSet Helmet, +9 ES=57.0 >= 56 yellow, HP%=18% >= 16%, atk=0, CR+CD>=16) -> triggers K3
            _make_item(
                "k3-valid",
                gear="Helmet",
                set_name="HealthSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Health",
                main_val=1800,
                substats=[
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "CriticalHitChancePercent", "value": 6, "rolls": 2},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "DefensePercent", "value": 5, "rolls": 1},
                ],
            ),
            # Valid K8 single-stat extreme (+12 Atk%=33% >= 32%) even with low ES (< 67 yellow at +12) -> saved by K8
            _make_item(
                "k8-extreme-atk",
                gear="Weapon",
                set_name="AttackSet",
                rank="Epic",
                level=85,
                enhance=12,
                substats=[
                    {"type": "AttackPercent", "value": 33, "rolls": 5},
                    {"type": "EffectResistancePercent", "value": 4, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 4, "rolls": 1},
                    {"type": "Health", "value": 160, "rolls": 1},
                ],
            ),
            # Lv85+15 low reforged ES (ref_es=72.5 < 80, ref_spd=4 < 12) -> filtered out of reforge_top
            _make_item(
                "reforge-low-gs-skip",
                gear="Weapon",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=15,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "AttackPercent", "value": 10, "rolls": 2},
                    {"type": "HealthPercent", "value": 10, "rolls": 2},
                    {"type": "DefensePercent", "value": 8, "rolls": 2},
                ],
            ),
            # Lv85+15 low reforged ES (<80) BUT reforged speed=12 (>=12 hard protect) -> kept in reforge_top
            _make_item(
                "reforge-low-gs-high-spd",
                gear="Helmet",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=15,
                main_type="Health",
                main_val=2700,
                substats=[
                    {"type": "Speed", "value": 10, "rolls": 3},
                    {"type": "AttackPercent", "value": 8, "rolls": 2},
                    {"type": "HealthPercent", "value": 8, "rolls": 2},
                    {"type": "DefensePercent", "value": 4, "rolls": 1},
                ],
            ),
        ]
        report = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        normal_by_id = {x["id"]: x for x in report["enhance_normal_top"]}
        stop_by_id = {x["id"]: x for x in report["enhance_stoploss_top"]}
        stop_ids = set(stop_by_id)
        reforge_ids = {x["id"] for x in report["reforge_top"]}

        self.assertIn("k3-low-es-trash", stop_ids)
        self.assertNotIn("k3-low-es-trash", normal_by_id)

        # k3-bad-set-main (RageSet Atk% ring, +9 split substats) must NOT trigger K3;
        # under post-Track-B-miss synergy check (normal tier when uncalibrated), it stop-losses as 四不像无协同
        self.assertIn("k3-bad-set-main", stop_by_id)
        self.assertIsNone(stop_by_id["k3-bad-set-main"]["k_rule"])
        self.assertEqual(stop_by_id["k3-bad-set-main"]["stoploss_type"], "四不像无协同")
        self.assertNotIn("k3-bad-set-main", normal_by_id)

        self.assertIn("k3-valid", normal_by_id)
        self.assertEqual(normal_by_id["k3-valid"]["k_rule"], "K3")

        self.assertIn("k8-extreme-atk", normal_by_id)
        self.assertEqual(normal_by_id["k8-extreme-atk"]["k_rule"], "K8")
        self.assertNotIn("k8-extreme-atk", stop_ids)

        self.assertNotIn("reforge-low-gs-skip", reforge_ids)
        self.assertEqual(report["summary"]["reforge_filtered_low_gs"], 1)
        self.assertEqual(report["summary"]["reforge_filtered_low_es"], 1)
        self.assertIn("reforge-low-gs-high-spd", reforge_ids)

    def test_v21_es_anchors_flat_conversion_and_revenge_purple_intercept(self) -> None:
        # 1) Exact main-stat ES anchors for Lv70/78/85/88/90 aligned with gear_eval.py
        base_subs = [{"type": "AttackPercent", "value": 10, "rolls": 2}, {"type": "HealthPercent", "value": 10, "rolls": 2}]
        expected_anchors = {
            70: (3.0, 6.0, 9.0, 12.5, 16.0, 20.0),
            78: (3.5, 7.0, 10.5, 14.0, 18.0, 22.5),
            85: (4.0, 8.0, 12.0, 16.0, 20.0, 25.0),
            88: (4.5, 8.5, 13.0, 17.5, 21.5, 26.5),
            90: (4.5, 9.0, 13.5, 18.0, 22.5, 27.5),
        }
        for lv, bonuses in expected_anchors.items():
            for enh, bonus in zip((0, 3, 6, 9, 12, 15), bonuses):
                it = _make_item(f"es-{lv}-{enh}", gear="Weapon", level=lv, enhance=enh, substats=base_subs)
                self.assertAlmostEqual(estimate_ingame_es(it, lv), 20.0 + bonus, places=1)

        # 2) Flat substat GS conversion: Atk/11, HP/56, Def/6
        flat_it = _make_item(
            "flat-conv",
            gear="Weapon",
            level=85,
            enhance=0,
            substats=[
                {"type": "Attack", "value": 44, "rolls": 1},     # 4.0
                {"type": "Health", "value": 224, "rolls": 1},    # 4.0
                {"type": "Defense", "value": 30, "rolls": 1},    # 5.0
                {"type": "Speed", "value": 3, "rolls": 1},       # 6.0
            ],
        )
        # sub GS = 19.0 + Lv85 +0 anchor 4.0 = 23.0
        self.assertAlmostEqual(estimate_ingame_es(flat_it, 85), 23.0, places=1)

        # 3) Real-world 20.2 ES RevengeSet Heroic +0 Armor must NOT round up to 22 and must be stopped
        revenge_purple = _make_item(
            "revenge-purple-202",
            gear="Armor",
            set_name="RevengeSet",
            rank="Heroic",
            level=85,
            enhance=0,
            main_type="Defense",
            main_val=300,
            substats=[
                {"type": "DefensePercent", "value": 7, "rolls": 1},
                {"type": "Health", "value": 178, "rolls": 1},
                {"type": "EffectivenessPercent", "value": 6, "rolls": 1},
            ],
        )
        self.assertAlmostEqual(estimate_ingame_es(revenge_purple, 85), 20.2, places=1)
        rep = evaluate_enhance_and_reforge([revenge_purple], self.catalog, top_n=20)
        self.assertTrue(any(x["id"] == "revenge-purple-202" for x in rep["enhance_stoploss_top"]))
        self.assertFalse(any(x["id"] == "revenge-purple-202" for x in rep["enhance_normal_top"]))

    def test_v21_cohesive_clusters_seven_rescues_and_right_main_check(self) -> None:
        items = [
            # Rescue 1: Pen CD% Neck (Atk%+HP%+Spd+flat Def, ES=31.3) -> {CD%, Atk%, HP%, Spd}
            _make_item(
                "rescue-1-pen-cd-neck",
                gear="Necklace",
                set_name="PenetrationSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="CriticalHitDamagePercent",
                main_val=65,
                substats=[
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "Defense", "value": 32, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                    {"type": "Speed", "value": 3, "rolls": 1},
                ],
            ),
            # Rescue 2: +9 Pen Def% Ring with 0-roll flat Attack (ES=62.1 >= 60 green) -> stage-split protects WIP!
            _make_item(
                "rescue-2-pen-def-ring-p9",
                gear="Ring",
                set_name="PenetrationSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="DefensePercent",
                main_val=60,
                substats=[
                    {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                    {"type": "HealthPercent", "value": 18, "rolls": 3},
                    {"type": "Attack", "value": 45, "rolls": 1},
                    {"type": "Speed", "value": 4, "rolls": 1},
                ],
            ),
            # Rescue 3: Speed Boots (Eff%+Atk%+HP%+flat Atk, ES=29.2) -> {Atk%, HP%, Eff%, Spd}
            _make_item(
                "rescue-3-spd-boots-eff-atk-hp",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="Speed",
                main_val=40,
                substats=[
                    {"type": "EffectivenessPercent", "value": 7, "rolls": 1},
                    {"type": "AttackPercent", "value": 7, "rolls": 1},
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                    {"type": "Attack", "value": 46, "rolls": 1},
                ],
            ),
            # Rescue 4: Health Helmet (HP%+Atk%+Res%+flat Def, ES=31.2) -> {Atk%, HP%, Def%, Res%, Spd}
            _make_item(
                "rescue-4-hp-helm-atk-hp-res",
                gear="Helmet",
                set_name="HealthSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="Health",
                main_val=2700,
                substats=[
                    {"type": "Defense", "value": 31, "rolls": 1},
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                    {"type": "AttackPercent", "value": 8, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 7, "rolls": 1},
                ],
            ),
            # Rescue 5: Speed CD% Neck (HP%+Def%+Spd+flat Def, ES=29.2) -> {Def%, HP%, CR%, CD%, Spd}
            _make_item(
                "rescue-5-spd-cd-neck-hp-def",
                gear="Necklace",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="CriticalHitDamagePercent",
                main_val=65,
                substats=[
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                    {"type": "Defense", "value": 31, "rolls": 1},
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "DefensePercent", "value": 5, "rolls": 1},
                ],
            ),
            # Rescue 6: Counter Def% Ring (CR%+HP%+CD%+flat Def, ES=31.1) -> {Def%, HP%, CR%, CD%, Spd}
            _make_item(
                "rescue-6-counter-def-ring",
                gear="Ring",
                set_name="CounterSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="DefensePercent",
                main_val=60,
                substats=[
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitDamagePercent", "value": 6, "rolls": 1},
                    {"type": "Defense", "value": 26, "rolls": 1},
                ],
            ),
            # Rescue 7: Counter Atk% Ring (HP%+Def%+Res%+flat HP, ES=29.2) -> {Atk%, HP%, Def%, Res%, Spd}
            _make_item(
                "rescue-7-counter-atk-res-ring",
                gear="Ring",
                set_name="CounterSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="AttackPercent",
                main_val=60,
                substats=[
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                    {"type": "DefensePercent", "value": 7, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 7, "rolls": 1},
                    {"type": "Health", "value": 180, "rolls": 1},
                ],
            ),
            # Intercept: HitSet Def% Ring with CD%+HP%+Atk%+flat Def -> main Def% incompatible with {CD%, Atk%, HP%, Spd}
            _make_item(
                "intercept-hit-def-ring",
                gear="Ring",
                set_name="HitSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="DefensePercent",
                main_val=60,
                substats=[
                    {"type": "CriticalHitDamagePercent", "value": 5, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                    {"type": "AttackPercent", "value": 5, "rolls": 1},
                    {"type": "Defense", "value": 32, "rolls": 1},
                ],
            ),
            # Intercept: +12 WIP single-flat where flat absorbed rolls>=2 -> stopped
            _make_item(
                "intercept-wip-flat-rolled",
                gear="Necklace",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=12,
                main_type="DefensePercent",
                main_val=60,
                substats=[
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "Health", "value": 401, "rolls": 2},
                    {"type": "HealthPercent", "value": 16, "rolls": 3},
                    {"type": "CriticalHitDamagePercent", "value": 12, "rolls": 2},
                ],
            ),
        ]
        rep = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        normal_ids = {x["id"] for x in rep["enhance_normal_top"]}
        stop_ids = {x["id"] for x in rep["enhance_stoploss_top"]}

        for rid in (
            "rescue-1-pen-cd-neck",
            "rescue-2-pen-def-ring-p9",
            "rescue-3-spd-boots-eff-atk-hp",
            "rescue-4-hp-helm-atk-hp-res",
            "rescue-5-spd-cd-neck-hp-def",
            "rescue-6-counter-def-ring",
            "rescue-7-counter-atk-res-ring",
        ):
            self.assertIn(rid, normal_ids, f"Expected {rid} to be rescued in enhance_normal_top")
            self.assertNotIn(rid, stop_ids)

        self.assertIn("intercept-hit-def-ring", stop_ids)
        self.assertNotIn("intercept-hit-def-ring", normal_ids)
        self.assertIn("intercept-wip-flat-rolled", stop_ids)

    def test_v21_four_leak_blocks_and_track_b_inversion_fix(self) -> None:
        items = [
            # 1) 0-flat four-uncohesive +0 Epic (not speed, not pure support) -> stopped on normal/abundant set
            _make_item(
                "leak-1-four-uncohesive",
                gear="Weapon",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 8, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 8, "rolls": 1},
                ],
            ),
            # 2a) Heroic +0 non-speed with 0 flats but NOT 3-cohesive (ES=28.0) -> stopped
            _make_item(
                "leak-2a-heroic-uncohesive",
                gear="Armor",
                set_name="HealthSet",
                rank="Heroic",
                level=85,
                enhance=0,
                main_type="Defense",
                main_val=300,
                substats=[
                    {"type": "DefensePercent", "value": 8, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 8, "rolls": 1},
                ],
            ),
            # 2b) Heroic +0 non-speed with 0 flats + 3 cohesive + ES>=22 -> passes!
            _make_item(
                "pass-2b-heroic-cohesive",
                gear="Helmet",
                set_name="PenetrationSet",
                rank="Heroic",
                level=85,
                enhance=0,
                main_type="Health",
                main_val=2700,
                substats=[
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                    {"type": "DefensePercent", "value": 7, "rolls": 1},
                    {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                ],
            ),
            # 3) <=Lv84 WIP (+9 Lv78 & +12 Lv80) without high speed jump -> stopped
            _make_item(
                "leak-3a-lv78-p9",
                gear="Necklace",
                set_name="HitSet",
                rank="Epic",
                level=78,
                enhance=9,
                main_type="CriticalHitDamagePercent",
                main_val=65,
                substats=[
                    {"type": "AttackPercent", "value": 14, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 7, "rolls": 1},
                    {"type": "Speed", "value": 4, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 20, "rolls": 3},
                ],
            ),
            _make_item(
                "leak-3b-lv80-p12",
                gear="Weapon",
                set_name="HealthSet",
                rank="Epic",
                level=80,
                enhance=12,
                substats=[
                    {"type": "HealthPercent", "value": 7, "rolls": 1},
                    {"type": "Speed", "value": 6, "rolls": 2},
                    {"type": "CriticalHitChancePercent", "value": 13, "rolls": 3},
                    {"type": "EffectResistancePercent", "value": 13, "rolls": 2},
                ],
            ),
            # 4a) SpeedSet Epic Armor +0 with 3 speed & low ES (23.2 < 28) -> MUST NOT enter Track B (no inversion!)
            _make_item(
                "inv-4a-spdset-armor-3spd-low",
                gear="Armor",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="Defense",
                main_val=300,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "Health", "value": 170, "rolls": 1},
                    {"type": "Defense", "value": 25, "rolls": 1},
                    {"type": "EffectResistancePercent", "value": 5, "rolls": 1},
                ],
            ),
            # 4b) Non-SpeedSet Epic Armor +0 with 3 speed, <=1 flat, ES=29.0 >= 28.0 -> ENTERS Track B (unified!)
            _make_item(
                "inv-4b-counter-armor-3spd-hi",
                gear="Armor",
                set_name="CounterSet",
                rank="Epic",
                level=85,
                enhance=0,
                main_type="Defense",
                main_val=300,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "HealthPercent", "value": 8, "rolls": 1},
                    {"type": "DefensePercent", "value": 8, "rolls": 1},
                    {"type": "Health", "value": 168, "rolls": 1},
                ],
            ),
            # 4c) Epic Weapon +0 with 3 speed + dual flats -> requires >=4 speed, rejected from Track B!
            _make_item(
                "inv-4c-epic-wpn-3spd-dualflat",
                gear="Weapon",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=0,
                substats=[
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "Attack", "value": 40, "rolls": 1},
                    {"type": "Health", "value": 170, "rolls": 1},
                    {"type": "AttackPercent", "value": 6, "rolls": 1},
                ],
            ),
        ]
        rep = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        normal_ids = {x["id"] for x in rep["enhance_normal_top"]}
        speed_ids = {x["id"] for x in rep["enhance_speed_top"]}
        stop_ids = {x["id"] for x in rep["enhance_stoploss_top"]}

        self.assertIn("leak-1-four-uncohesive", stop_ids)
        self.assertIn("leak-2a-heroic-uncohesive", stop_ids)
        self.assertIn("pass-2b-heroic-cohesive", normal_ids)
        self.assertIn("leak-3a-lv78-p9", stop_ids)
        self.assertIn("leak-3b-lv80-p12", stop_ids)
        self.assertNotIn("inv-4a-spdset-armor-3spd-low", speed_ids)
        self.assertIn("inv-4a-spdset-armor-3spd-low", stop_ids)
        self.assertIn("inv-4b-counter-armor-3spd-hi", speed_ids)
        self.assertNotIn("inv-4c-epic-wpn-3spd-dualflat", speed_ids)
        self.assertIn("inv-4c-epic-wpn-3spd-dualflat", stop_ids)

    def test_v21_exact_k1_to_k8_rules(self) -> None:
        items = [
            # K1 必暴核 (cr=0, atk=16, cd=14, +9 yellow ES=57.0)
            _make_item(
                "k1-valid",
                gear="Weapon",
                set_name="DestructionSet",
                rank="Epic",
                level=85,
                enhance=9,
                substats=[
                    {"type": "AttackPercent", "value": 16, "rolls": 3},
                    {"type": "CriticalHitDamagePercent", "value": 14, "rolls": 2},
                    {"type": "HealthPercent", "value": 5, "rolls": 1},
                    {"type": "DefensePercent", "value": 4, "rolls": 1},
                ],
            ),
            # K2 无暴攻核 (cr=0, cd=0, atk=18, hp+def+spd*2>=18, +9 yellow ES=57.0)
            _make_item(
                "k2-valid",
                gear="Weapon",
                set_name="AttackSet",
                rank="Epic",
                level=85,
                enhance=9,
                substats=[
                    {"type": "AttackPercent", "value": 18, "rolls": 3},
                    {"type": "HealthPercent", "value": 11, "rolls": 2},
                    {"type": "DefensePercent", "value": 8, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 4, "rolls": 1},
                ],
            ),
            # K4 防核体系 (def=18, hp+res=18, +9 yellow ES=56.0)
            _make_item(
                "k4-valid",
                gear="Armor",
                set_name="CounterSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Defense",
                main_val=300,
                substats=[
                    {"type": "DefensePercent", "value": 18, "rolls": 3},
                    {"type": "HealthPercent", "value": 10, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 8, "rolls": 1},
                    {"type": "AttackPercent", "value": 4, "rolls": 1},
                ],
            ),
            # K5 命中输出 (eff=17, atk=14, +9 yellow ES=57.0)
            _make_item(
                "k5-valid",
                gear="Weapon",
                set_name="HitSet",
                rank="Epic",
                level=85,
                enhance=9,
                substats=[
                    {"type": "EffectivenessPercent", "value": 17, "rolls": 3},
                    {"type": "AttackPercent", "value": 14, "rolls": 2},
                    {"type": "Speed", "value": 3, "rolls": 1},
                    {"type": "HealthPercent", "value": 4, "rolls": 1},
                ],
            ),
            # K6 抗性反手 (res=18, atk=14, +9 yellow ES=56.0)
            _make_item(
                "k6-valid",
                gear="Weapon",
                set_name="CounterSet",
                rank="Epic",
                level=85,
                enhance=9,
                substats=[
                    {"type": "EffectResistancePercent", "value": 18, "rolls": 3},
                    {"type": "AttackPercent", "value": 14, "rolls": 2},
                    {"type": "HealthPercent", "value": 4, "rolls": 1},
                    {"type": "DefensePercent", "value": 4, "rolls": 1},
                ],
            ),
            # K7 输出套全肉散件 (DestructionSet Armor, hp=16, hp+def+res+eff=42, +9 yellow ES=58.0)
            _make_item(
                "k7-valid",
                gear="Armor",
                set_name="DestructionSet",
                rank="Epic",
                level=85,
                enhance=9,
                main_type="Defense",
                main_val=300,
                substats=[
                    {"type": "HealthPercent", "value": 16, "rolls": 3},
                    {"type": "DefensePercent", "value": 12, "rolls": 2},
                    {"type": "EffectResistancePercent", "value": 8, "rolls": 1},
                    {"type": "EffectivenessPercent", "value": 6, "rolls": 1},
                ],
            ),
        ]
        rep = evaluate_enhance_and_reforge(items, self.catalog, top_n=50)
        by_id = {x["id"]: x for x in rep["enhance_normal_top"]}
        for kid, expected_code in (
            ("k1-valid", "K1"),
            ("k2-valid", "K2"),
            ("k4-valid", "K4"),
            ("k5-valid", "K5"),
            ("k6-valid", "K6"),
            ("k7-valid", "K7"),
        ):
            self.assertIn(kid, by_id, f"{kid} missing from enhance_normal_top")
            self.assertIn(expected_code, by_id[kid]["k_rules"])

    def test_v21_dynamic_account_growth_scarcity_lock_and_unknown_set(self) -> None:
        # 1) is_locked recognizes both `locked` and live-export raw field `l`
        self.assertTrue(is_locked({"id": "l1", "l": True}))
        self.assertTrue(is_locked({"id": "l2", "locked": True}))
        self.assertFalse(is_locked({"id": "l3", "l": False}))
        aug_l = augment_item({"id": "l4", "gear": "Weapon", "set": "SpeedSet", "level": 85, "l": True})
        self.assertTrue(aug_l["locked"])

        # Helper to synthesize an account inventory at a given maturity stage
        def _make_account(lv90_n: int, lv85_p15_n: int, gs_each: int, top_spd: int, imm_n: int) -> list[dict[str, Any]]:
            inv: list[dict[str, Any]] = []
            slots = ("Weapon", "Helmet", "Armor", "Necklace", "Ring", "Boots")
            for idx in range(lv90_n):
                sl = slots[idx % len(slots)]
                spd_val = top_spd if (idx < 30 and sl != "Boots") else 8
                rem = max(4, gs_each - spd_val * 2)
                inv.append(
                    _make_item(
                        f"lv90-{idx}",
                        gear=sl,
                        set_name="SpeedSet",
                        level=90,
                        enhance=15,
                        main_type="Speed" if sl == "Boots" else "Attack",
                        substats=[
                            {"type": "Speed", "value": spd_val, "rolls": 4},
                            {"type": "AttackPercent", "value": rem // 2, "rolls": 3},
                            {"type": "HealthPercent", "value": rem - rem // 2, "rolls": 2},
                        ],
                    )
                )
            for idx in range(lv85_p15_n):
                sl = slots[idx % len(slots)]
                inv.append(
                    _make_item(
                        f"lv85-{idx}",
                        gear=sl,
                        set_name="HealthSet",
                        level=85,
                        enhance=15,
                        main_type="Speed" if sl == "Boots" else "Attack",
                        substats=[
                            {"type": "AttackPercent", "value": gs_each // 2, "rolls": 4},
                            {"type": "HealthPercent", "value": gs_each - gs_each // 2, "rolls": 4},
                        ],
                    )
                )
            for idx in range(imm_n):
                sl = slots[idx % len(slots)]
                inv.append(
                    _make_item(
                        f"imm-{idx}",
                        gear=sl,
                        set_name="ImmunitySet",
                        level=85,
                        enhance=15,
                        main_type="Speed" if sl == "Boots" else "Attack",
                        substats=[
                            {"type": "HealthPercent", "value": 30, "rolls": 4},
                            {"type": "DefensePercent", "value": 28, "rolls": 4},
                        ],
                    )
                )
            return inv

        # 2) Account growth progression: early -> mid_late -> endgame
        early_prof = build_account_profile(_make_account(10, 50, gs_each=52, top_spd=14, imm_n=10), self.catalog)
        mid_prof = build_account_profile(_make_account(120, 120, gs_each=60, top_spd=17, imm_n=15), self.catalog)
        end_prof = build_account_profile(_make_account(520, 60, gs_each=68, top_spd=22, imm_n=110), self.catalog)

        self.assertEqual(early_prof["stage"], "early")
        self.assertEqual(early_prof["reforge_min_es"], 74.0)
        self.assertEqual(early_prof["plus0_strictness_delta"], -1.0)
        self.assertEqual(early_prof["slot_speed_lines"]["Weapon"]["spd_protect_line"], 12)
        self.assertIn("ImmunitySet", early_prof["scarce_sets"])

        self.assertEqual(mid_prof["stage"], "mid_late")
        self.assertEqual(mid_prof["reforge_min_es"], 80.0)
        self.assertEqual(mid_prof["plus0_strictness_delta"], 0.0)
        self.assertEqual(mid_prof["slot_speed_lines"]["Weapon"]["spd_protect_line"], 13)
        self.assertIn("ImmunitySet", mid_prof["scarce_sets"])
        self.assertIn("SpeedSet", mid_prof["abundant_sets"])

        self.assertEqual(end_prof["stage"], "endgame")
        self.assertEqual(end_prof["reforge_min_es"], 84.0)
        self.assertEqual(end_prof["plus0_strictness_delta"], 1.0)
        # Top-5 speed >= 21 -> dynamic speed protection rises to 15!
        self.assertEqual(end_prof["slot_speed_lines"]["Weapon"]["spd_protect_line"], 15)
        # ImmunitySet grew from 15 (<30 scarce) to 110 (>=100 abundant) -> auto-tightened!
        self.assertNotIn("ImmunitySet", end_prof["scarce_sets"])
        self.assertIn("ImmunitySet", end_prof["abundant_sets"])

        # 3) Dynamic scarcity protection + unknown future-patch set protection + locked +15 skip + summary metadata
        base_mid = _make_account(120, 120, gs_each=60, top_spd=17, imm_n=10)
        scarce_uncohesive = _make_item(
            "scarce-imm-uncohesive",
            gear="Weapon",
            set_name="ImmunitySet",
            rank="Epic",
            level=85,
            enhance=0,
            substats=[
                {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                {"type": "HealthPercent", "value": 8, "rolls": 1},
                {"type": "EffectivenessPercent", "value": 8, "rolls": 1},
                {"type": "EffectResistancePercent", "value": 8, "rolls": 1},
            ],
        )
        scarce_yellow_grace = _make_item(
            "scarce-imm-yellow-grace",
            gear="Helmet",
            set_name="ImmunitySet",
            rank="Epic",
            level=85,
            enhance=6,
            main_type="Health",
            main_val=1500,
            substats=[
                {"type": "HealthPercent", "value": 12, "rolls": 2},
                {"type": "DefensePercent", "value": 10, "rolls": 2},
                {"type": "EffectResistancePercent", "value": 10, "rolls": 2},
            ],
        )  # ES = 32 + 12 = 44.0 (yellow 45.0 - 1.0 grace -> manual review!)
        unknown_patch_set = _make_item(
            "unknown-future-set-item",
            gear="Weapon",
            set_name="AstralNovaSet",
            rank="Epic",
            level=85,
            enhance=0,
            substats=[
                {"type": "Attack", "value": 35, "rolls": 1},
                {"type": "Health", "value": 150, "rolls": 1},
                {"type": "Defense", "value": 25, "rolls": 1},
                {"type": "EffectivenessPercent", "value": 4, "rolls": 1},
            ],
        )
        locked_low_p15 = _make_item(
            "locked-low-p15",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Epic",
            level=85,
            enhance=15,
            substats=[
                {"type": "AttackPercent", "value": 12, "rolls": 2},
                {"type": "HealthPercent", "value": 10, "rolls": 2},
                {"type": "DefensePercent", "value": 8, "rolls": 2},
                {"type": "EffectivenessPercent", "value": 6, "rolls": 2},
            ],
            extra={"l": True},
        )
        rep = evaluate_enhance_and_reforge(
            base_mid + [scarce_uncohesive, scarce_yellow_grace, unknown_patch_set, locked_low_p15],
            self.catalog,
            top_n=50,
        )
        mr_by_id = {x["id"]: x for x in rep["enhance_manual_review_top"]}
        stop_ids = {x["id"] for x in rep["enhance_stoploss_top"]}
        retire_ids = {x["id"] for x in rep["plus15_retire_top"]}

        self.assertIn("scarce-imm-uncohesive", mr_by_id)
        self.assertNotIn("scarce-imm-uncohesive", stop_ids)
        self.assertIn("scarce-imm-yellow-grace", mr_by_id)
        self.assertNotIn("scarce-imm-yellow-grace", stop_ids)
        self.assertIn("unknown-future-set-item", mr_by_id)
        self.assertNotIn("unknown-future-set-item", stop_ids)
        self.assertIn("未知新套装", mr_by_id["unknown-future-set-item"]["reason"])
        self.assertIn("同步上游数据", mr_by_id["unknown-future-set-item"]["reason"])
        # Locked low-ES +15 (via raw live-export `l: True`) MUST NOT appear in plus15_retire_top
        self.assertNotIn("locked-low-p15", retire_ids)

        summary = rep["summary"]
        self.assertEqual(summary["rule_version"], RULE_VERSION)
        self.assertIn("game_baseline", summary)
        self.assertIn("account_profile", summary)
        self.assertIn("herodata_stale", summary)
        self.assertEqual(summary["unknown_sets_detected"], ["AstralNovaSet"])
        self.assertTrue(any("AstralNovaSet" in w for w in summary["herodata_warnings"]))

    def test_storage_flag_parsing_and_herodata_staleness_warning(self) -> None:
        # 1) storage parsing: never confuse live-export hex field `s` or string "false" with storage=True
        it_s_only = augment_item({"id": "st-1", "gear": "Weapon", "set": "SpeedSet", "level": 85, "s": "storage"})
        it_str_false = augment_item({"id": "st-2", "gear": "Weapon", "set": "SpeedSet", "level": 85, "storage": "false"})
        it_true = augment_item({"id": "st-3", "gear": "Weapon", "set": "SpeedSet", "level": 85, "storage": True})
        self.assertFalse(it_s_only["storage"])
        self.assertFalse(it_str_false["storage"])
        self.assertTrue(it_true["storage"])

        # 2) herodata.json > 30 days (from gear_rules.json) stale warning in fribbels_status
        stale_repo_dir = self.tmp_path / "stale_repo"
        stale_data_dir = stale_repo_dir / "data"
        hero_cache = stale_data_dir / "cache" / "herodata.json"
        hero_cache.parent.mkdir(parents=True, exist_ok=True)
        hero_cache.write_text('{"Adventurer Ras": {"rarity": 3}}', encoding="utf-8")
        old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=45)).timestamp()
        os.utime(hero_cache, (old_ts, old_ts))

        stale_cfg = RuntimeConfig.from_env(repo_dir=stale_repo_dir, saves_dir=self.tmp_path)
        stale_catalog = GameCatalog(stale_data_dir)
        stale_service = FribbelsService(stale_cfg, catalog=stale_catalog, backend=self.fake_backend)
        st = stale_service.status()
        self.assertTrue(st["catalog"]["herodata_stale"])
        self.assertGreaterEqual(st["catalog"]["herodata_age_days"], 44)
        self.assertIn("New Moon Luna", st["catalog"]["missing_heroes"])
        self.assertTrue(any("超过 30 天" in w for w in st["catalog"]["warnings"]))
        self.assertTrue(any("未收录的新英雄" in w for w in st["catalog"]["warnings"]))

    def test_sync_upstream_categories_and_no_fetch_check(self) -> None:
        cats = categorize_upstream_files(
            [
                "data/cache/herodata.json",
                "data/cache/artifactdata.json",
                "data/locales/zh/translation.json",
                "data/cachedimages/c2066_s.png",
                "backend/src/main/java/com/fribbels/Main.java",
                "app/js/lib/api.js",
            ]
        )
        self.assertTrue(cats["hero_data_updated"])
        self.assertTrue(cats["artifact_data_updated"])
        self.assertEqual(len(cats["locale_updates"]), 1)
        self.assertEqual(cats["cached_images_count"], 1)
        self.assertEqual(len(cats["backend_updates"]), 1)
        self.assertEqual(len(cats["frontend_updates"]), 1)

        # Real local git --no-fetch check against current repo
        info = check_upstream(fetch=False, repo_dir=ROOT_DIR)
        self.assertEqual(info["upstream_ref"], "upstream/main")
        self.assertIn(info["conflict_risk"], ("none", "overlap"))
        self.assertIn("data_updates", info)

    def test_cli_routing_and_live_export_detection(self) -> None:
        self.assertTrue(is_live_export_payload({"heroes": [{"id": 123, "name": "Ras"}], "items": [], "inventory": []}))
        self.assertFalse(
            is_live_export_payload(
                {"heroes": [{"id": "uuid-1", "name": "Ras", "equipment": {}}], "items": [{"id": "1", "augmentedStats": {}}]}
            )
        )

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = cli_main(["heroes", "--query", "新月露娜"], service=self.service)
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["matched_count"], 1)
        self.assertEqual(parsed["heroes"][0]["name_zh"], "新月露娜")

    def test_max_permutations_guardrail_and_recent_saves(self) -> None:
        # Recent saves discovery
        s1 = self.tmp_path / "2026-12-07-live-export.json"
        s1.write_text('{"heroes":[],"items":[]}', encoding="utf-8")
        st = self.service.status(auto_start=False)
        self.assertTrue(any(x["name"] == "2026-12-07-live-export.json" for x in st["saves"]["recent_saves"]))

        # Permutation safety guardrail triggers cleanly without invoking Java
        res = self.service.optimize(
            hero="冒险家拉斯",
            allow_equipped_items=True,
            max_permutations=1,
        )
        self.assertFalse(res["ok"])
        self.assertIn("组合空间过大", res["error"])
        self.assertGreater(res["estimated_permutations"], 1)

    def test_asar_streaming_patcher_roundtrip(self) -> None:
        import struct
        from scripts.deploy_local_app import patch_asar, read_asar_header

        # Create a minimal valid ASAR with 2 files: a.txt (keep) and js/b.js (replace)
        raw_a = b"KEEP-ME-EXACTLY-12345"
        raw_b = b"console.log('old');"
        hdr = {
            "files": {
                "a.txt": {"size": len(raw_a), "offset": "0"},
                "js": {"files": {"b.js": {"size": len(raw_b), "offset": str(len(raw_a))}}},
            }
        }
        hb = json.dumps(hdr, separators=(",", ":")).encode("utf-8")
        pad = (4 - len(hb) % 4) % 4
        phb = hb + b"\x00" * pad
        prefix = struct.pack("<IIII", 4, 8 + len(phb), 4 + len(phb), len(hb))
        asar_file = self.tmp_path / "test.asar"
        asar_file.write_bytes(prefix + phb + raw_a + raw_b)

        new_b = self.tmp_path / "new_b.js"
        new_b.write_bytes(b"global.TEST = true;\nconsole.log('new-24-sets');")
        new_c = self.tmp_path / "new_icon.png"
        new_c.write_bytes(b"\x89PNG\r\n\x1a\nFAKEICON")

        info = patch_asar(asar_file, {"js/b.js": new_b, "assets/setfervor.png": new_c})
        self.assertEqual(info["total_files"], 3)
        self.assertEqual(info["replaced_files"], 1)
        self.assertEqual(info["added_files"], 1)

        out_hdr, out_off = read_asar_header(asar_file)
        with asar_file.open("rb") as f:
            # Verify untouched file byte-for-byte
            meta_a = out_hdr["files"]["a.txt"]
            f.seek(out_off + int(meta_a["offset"]))
            self.assertEqual(f.read(int(meta_a["size"])), raw_a)
            # Verify replaced file
            meta_b = out_hdr["files"]["js"]["files"]["b.js"]
            f.seek(out_off + int(meta_b["offset"]))
            self.assertEqual(f.read(int(meta_b["size"])), new_b.read_bytes())
            # Verify added file
            meta_c = out_hdr["files"]["assets"]["files"]["setfervor.png"]
            f.seek(out_off + int(meta_c["offset"]))
            self.assertEqual(f.read(int(meta_c["size"])), new_c.read_bytes())

    def test_ssot_gear_rules_env_override_and_summary_metadata(self) -> None:
        default_rules = load_gear_rules()
        self.assertEqual(default_rules["rule_version"], RULE_VERSION)
        self.assertEqual(default_rules["game_baseline"], GAME_BASELINE)
        self.assertEqual(len(default_rules["cohesive_clusters"]), 11)
        self.assertEqual(default_rules["track_b_speed_rules"]["mid_stages"]["heroic_other"]["9"], 12)
        self.assertEqual(default_rules["track_b_speed_rules"]["mid_stages"]["heroic_other"]["12"], 12)

        sample_item = {
            "id": "ssot-p0-wpn",
            "level": 85,
            "rank": "Epic",
            "enhance": 0,
            "set": "SpeedSet",
            "gear": "Weapon",
            "main": {"type": "Attack", "value": 100},
            "substats": [
                {"type": "AttackPercent", "value": 7, "rolls": 1},
                {"type": "CriticalHitChancePercent", "value": 5, "rolls": 1},
                {"type": "CriticalHitDamagePercent", "value": 6.5, "rolls": 1},
                {"type": "HealthPercent", "value": 0, "rolls": 1},
            ],
        }
        # Default bundled rules (ES=26.4 >= 26.0 -> keep)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("E7_GEAR_RULES_PATH", None)
            rep_default = evaluate_enhance_and_reforge([sample_item], self.catalog, top_n=10)
            self.assertEqual(rep_default["summary"]["rules_source"], "bundled")
            self.assertEqual(rep_default["summary"]["rule_version"], RULE_VERSION)
            self.assertEqual(rep_default["summary"]["game_baseline"], GAME_BASELINE)
            self.assertTrue(any(x["id"] == "ssot-p0-wpn" for x in rep_default["enhance_normal_top"]))
            self.assertTrue(evaluate_piece(sample_item)["verdict"].startswith("✅"))

        # Custom env override raises +0 synergy threshold to 35.0 -> flips to stoploss
        custom = copy.deepcopy(default_rules)
        custom["rule_version"] = "2.1-custom-env-test"
        custom["stage_thresholds"]["epic_85"]["plus0_base"]["synergy"] = 35.0
        custom_path = self.tmp_path / "custom_gear_rules.json"
        custom_path.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")

        with mock.patch.dict(os.environ, {"E7_GEAR_RULES_PATH": str(custom_path)}):
            loaded_custom = load_gear_rules()
            self.assertEqual(loaded_custom["rule_version"], "2.1-custom-env-test")
            rep_env = evaluate_enhance_and_reforge([sample_item], self.catalog, top_n=10)
            self.assertEqual(rep_env["summary"]["rules_source"], "env")
            self.assertEqual(rep_env["summary"]["rule_version"], "2.1-custom-env-test")
            self.assertTrue(any(x["id"] == "ssot-p0-wpn" for x in rep_env["enhance_stoploss_top"]))
            self.assertFalse(any(x["id"] == "ssot-p0-wpn" for x in rep_env["enhance_normal_top"]))
            self.assertTrue(evaluate_piece(sample_item)["verdict"].startswith("❌"))

        # Missing env path raises FileNotFoundError cleanly
        missing_path = self.tmp_path / "nonexistent_gear_rules.json"
        with mock.patch.dict(os.environ, {"E7_GEAR_RULES_PATH": str(missing_path)}):
            with self.assertRaises(FileNotFoundError):
                load_gear_rules()

    def test_heroic_p9_12spd_necklace_protected_in_track_b(self) -> None:
        p9_neck = _make_item(
            "heroic-p9-12spd-neck",
            gear="Necklace",
            set_name="CriticalSet",
            rank="Heroic",
            level=85,
            enhance=9,
            main_type="CriticalHitDamagePercent",
            main_val=40,
            substats=[
                {"type": "Speed", "value": 12, "rolls": 4},
                {"type": "AttackPercent", "value": 7, "rolls": 1},
                {"type": "HealthPercent", "value": 6, "rolls": 1},
            ],
        )
        p12_neck = _make_item(
            "heroic-p12-12spd-neck",
            gear="Necklace",
            set_name="CriticalSet",
            rank="Heroic",
            level=85,
            enhance=12,
            main_type="CriticalHitDamagePercent",
            main_val=50,
            substats=[
                {"type": "Speed", "value": 12, "rolls": 4},
                {"type": "AttackPercent", "value": 7, "rolls": 1},
                {"type": "HealthPercent", "value": 6, "rolls": 1},
                {"type": "DefensePercent", "value": 6, "rolls": 1},
            ],
        )
        rep = evaluate_enhance_and_reforge([p9_neck, p12_neck], self.catalog, top_n=20)
        speed_ids = {x["id"] for x in rep["enhance_speed_top"]}
        stop_ids = {x["id"] for x in rep["enhance_stoploss_top"]}

        self.assertIn("heroic-p9-12spd-neck", speed_ids)
        self.assertNotIn("heroic-p9-12spd-neck", stop_ids)
        self.assertIn("heroic-p12-12spd-neck", speed_ids)
        self.assertNotIn("heroic-p12-12spd-neck", stop_ids)

        sp = evaluate_piece(p9_neck)
        self.assertTrue(sp["verdict"].startswith("🔥"), sp["verdict"])
        self.assertIn("+9红线12速", sp["verdict"])

    def test_mod_gem_rules_candidates_and_single_item_advice(self) -> None:
        # 1) rolls=1 optimal high-mod-potential +15 helmet -> recommended & in mod_candidates_top
        opt_helm = _make_item(
            "mod-opt-helm",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=90,
            enhance=15,
            main_type="Health",
            main_val=2835,
            substats=[
                {"type": "AttackPercent", "value": 24, "rolls": 3},
                {"type": "CriticalHitChancePercent", "value": 12, "rolls": 2},
                {"type": "Speed", "value": 12, "rolls": 3},
                {"type": "Attack", "value": 45, "rolls": 1},
            ],
        )
        # 2) rolls=3 heavy loss -> not recommended, warns 不建议洗
        heavy_helm = _make_item(
            "mod-heavy-loss",
            gear="Helmet",
            set_name="DestructionSet",
            rank="Epic",
            level=90,
            enhance=15,
            main_type="Health",
            main_val=2835,
            substats=[
                {"type": "AttackPercent", "value": 16, "rolls": 2},
                {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                {"type": "Speed", "value": 8, "rolls": 2},
                {"type": "Attack", "value": 120, "rolls": 3},
            ],
        )
        # 3) Weapon forbids Defense / DefensePercent
        weapon_no_def = _make_item(
            "mod-wpn-forbid-def",
            gear="Weapon",
            set_name="HealthSet",
            rank="Epic",
            level=90,
            enhance=15,
            main_type="Attack",
            main_val=525,
            substats=[
                {"type": "HealthPercent", "value": 24, "rolls": 3},
                {"type": "Speed", "value": 12, "rolls": 3},
                {"type": "EffectivenessPercent", "value": 16, "rolls": 2},
                {"type": "Attack", "value": 45, "rolls": 1},
            ],
        )
        # 4) Armor forbids Attack / AttackPercent
        armor_no_atk = _make_item(
            "mod-armor-forbid-atk",
            gear="Armor",
            set_name="DestructionSet",
            rank="Epic",
            level=90,
            enhance=15,
            main_type="Defense",
            main_val=310,
            substats=[
                {"type": "CriticalHitChancePercent", "value": 14, "rolls": 3},
                {"type": "CriticalHitDamagePercent", "value": 20, "rolls": 3},
                {"type": "Speed", "value": 10, "rolls": 2},
                {"type": "Health", "value": 190, "rolls": 1},
            ],
        )
        # 5) Already modified slot locks recommendation to that single slot
        locked_mod_helm = _make_item(
            "mod-locked-slot",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=90,
            enhance=15,
            main_type="Health",
            main_val=2835,
            substats=[
                {"type": "AttackPercent", "value": 20, "rolls": 3},
                {"type": "CriticalHitChancePercent", "value": 12, "rolls": 2},
                {"type": "CriticalHitDamagePercent", "value": 5, "rolls": 1, "modified": True},
                {"type": "Defense", "value": 35, "rolls": 1},
            ],
        )
        # 6) Borderline Lv85+15 (ref_es=77.3 < 80) rescued from retire by high_mod_potential (post_mod_reforged_es >= 80)
        mod_rescued_p15 = _make_item(
            "mod-rescued-p15",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=85,
            enhance=15,
            main_type="Health",
            main_val=2700,
            substats=[
                {"type": "AttackPercent", "value": 16, "rolls": 3},
                {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                {"type": "Speed", "value": 6, "rolls": 2},
                {"type": "Attack", "value": 33, "rolls": 1},
            ],
        )

        mp_opt = recommend_mod_gem(opt_helm)
        self.assertTrue(mp_opt["recommended"])
        self.assertTrue(mp_opt["high_mod_potential"])
        self.assertEqual(mp_opt["tier"], "optimal")
        self.assertEqual(mp_opt["source_stat"], "Attack")
        self.assertEqual(mp_opt["source_rolls"], 1)
        self.assertEqual(mp_opt["target_stat"], "CriticalHitDamagePercent")
        self.assertGreater(mp_opt["post_mod_effective_gs"], mp_opt["pre_mod_effective_gs"])

        mp_heavy = recommend_mod_gem(heavy_helm)
        self.assertFalse(mp_heavy["recommended"])
        self.assertEqual(mp_heavy["tier"], "heavy_loss")
        self.assertIn("不建议洗", mp_heavy["warning"])

        mp_wpn = recommend_mod_gem(weapon_no_def)
        self.assertNotIn(mp_wpn["target_stat"], ("Defense", "DefensePercent"))

        mp_arm = recommend_mod_gem(armor_no_atk)
        self.assertTrue(mp_arm["recommended"])
        self.assertNotIn(mp_arm["target_stat"], ("Attack", "AttackPercent"))

        mp_lock = recommend_mod_gem(locked_mod_helm)
        self.assertTrue(mp_lock["locked_to_modified_slot"])
        self.assertEqual(mp_lock["modified_slot_index"], 2)
        self.assertEqual(mp_lock["source_index"], 2)
        self.assertEqual(mp_lock["source_stat"], "CriticalHitDamagePercent")

        rep = evaluate_enhance_and_reforge(
            [opt_helm, heavy_helm, weapon_no_def, armor_no_atk, locked_mod_helm, mod_rescued_p15],
            self.catalog,
            top_n=20,
        )
        self.assertIn("mod_candidates_top", rep)
        self.assertGreaterEqual(rep["summary"]["mod_candidates_count"], 2)
        mod_top_by_id = {x["id"]: x for x in rep["mod_candidates_top"]}
        self.assertIn("mod-opt-helm", mod_top_by_id)
        self.assertNotIn("mod-heavy-loss", mod_top_by_id)
        self.assertEqual(mod_top_by_id["mod-opt-helm"]["source_stat"], "Attack")
        self.assertEqual(mod_top_by_id["mod-opt-helm"]["target_stat"], "CriticalHitDamagePercent")
        self.assertGreater(mod_top_by_id["mod-opt-helm"]["effective_gs_gain"], 0)
        self.assertIn("mod_advice", mod_top_by_id["mod-opt-helm"])
        # High-mod-potential borderline +15 is rescued from plus15_retire_top
        retire_ids = {x["id"] for x in rep["plus15_retire_top"]}
        self.assertNotIn("mod-rescued-p15", retire_ids)

    def test_golden_cases_47_full_zero_drift_regression(self) -> None:
        env_golden = os.environ.get("E7_GOLDEN_CASES_PATH", "").strip()
        golden_path = Path(env_golden).expanduser() if env_golden else (Path(__file__).resolve().with_name("golden_cases.json"))
        self.assertTrue(golden_path.is_file(), f"Missing golden_cases.json: {golden_path}")
        payload = json.loads(golden_path.read_text(encoding="utf-8"))
        cases = payload["cases"]
        self.assertEqual(payload["rule_version"], "2.2")
        self.assertEqual(len(cases), 47)

        for case in cases:
            cid = case["id"]
            with self.subTest(case=cid):
                stage = case.get("stage", "mid_late")
                set_counts = case.get("set_counts")
                slot_set_counts = None
                if case.get("slot_set_counts"):
                    slot_set_counts = {tuple(k.split(":")): v for k, v in case["slot_set_counts"].items()}
                res = evaluate_piece(
                    case["item"],
                    set_counts=set_counts,
                    slot_set_counts=slot_set_counts,
                    stage=stage,
                )
                exp = case["expected"]
                if "verdict_prefix" in exp:
                    self.assertTrue(
                        res["verdict"].startswith(exp["verdict_prefix"]),
                        f"{cid}: expected prefix {exp['verdict_prefix']}, got {res['verdict']}",
                    )
                for needle in exp.get("verdict_contains", []):
                    self.assertIn(needle, res["verdict"], f"{cid}: missing {needle} in {res['verdict']}")
                if "effective_level" in exp:
                    self.assertEqual(res["effective_level"], exp["effective_level"])
                if "es" in exp:
                    self.assertAlmostEqual(res["es"], exp["es"], places=1)
                if "gs" in exp:
                    self.assertAlmostEqual(res["gs"], exp["gs"], places=1)
                if "spd" in exp:
                    self.assertEqual(res["spd"], exp["spd"])
                if "scarcity" in exp:
                    self.assertEqual(res["scarcity"], exp["scarcity"])
                if "account_stage" in exp:
                    self.assertEqual(res["account_stage"], exp["account_stage"])
                for tag in exp.get("archetypes_include", []):
                    self.assertTrue(
                        any(tag in a for a in res["archetypes"]),
                        f"{cid}: expected archetype {tag} in {res['archetypes']}",
                    )
                if "reforged_gs" in exp:
                    self.assertAlmostEqual(res["reforged_gs"], exp["reforged_gs"], places=1)
                if "reforged_es" in exp:
                    self.assertAlmostEqual(res["reforged_es"], exp["reforged_es"], places=1)
                if "reforged_spd" in exp:
                    self.assertEqual(res["reforged_spd"], exp["reforged_spd"])
                if "mod_gem" in exp:
                    mp = recommend_mod_gem(case["item"])
                    mexp = exp["mod_gem"]
                    for field_key in (
                        "recommended",
                        "high_mod_potential",
                        "range_tier",
                        "locked_to_modified_slot",
                        "modified_slot_index",
                        "source_index",
                        "source_stat",
                        "source_rolls",
                        "target_stat",
                        "expected_range",
                        "expected_value",
                        "tier",
                    ):
                        if field_key in mexp:
                            self.assertEqual(mp[field_key], mexp[field_key], f"{cid}.mod_gem.{field_key}")
                    if "warning_contains" in mexp:
                        self.assertIn(mexp["warning_contains"], mp["warning"])
                    if "target_stat_not_in" in mexp:
                        self.assertNotIn(mp["target_stat"], mexp["target_stat_not_in"])
                    if "source_stat_not_in" in mexp:
                        self.assertNotIn(mp["source_stat"], mexp["source_stat_not_in"])
                if "eval_mod_potential" in exp:
                    emp = res["mod_potential"]
                    self.assertEqual(res["mod_advice"], emp)
                    for fk, fv in exp["eval_mod_potential"].items():
                        self.assertEqual(emp[fk], fv, f"{cid}.eval_mod_potential.{fk}")

                # Cross-check batch evaluator (`evaluate_enhance_and_reforge`) parity on enhance < 15 cases
                if int(case["item"].get("enhance", 0)) < 15 and "verdict_prefix" in exp:
                    prof = build_account_profile([], catalog=self.catalog, stage_override=stage)
                    if set_counts is not None:
                        prof["calibrated"] = True
                        prof["_set_counts"] = dict(set_counts)
                        prof["_slot_set_counts"] = dict(slot_set_counts or {})
                        if not slot_set_counts:
                            # Mirror evaluate_piece when only set_counts is given: avoid slot_cnt=0 triggering scarce
                            prof["_slot_set_counts"] = {
                                (s, case["item"].get("gear", "")): max(3, int(c))
                                for s, c in set_counts.items()
                            }
                    batch_item = dict(case["item"])
                    batch_item.setdefault("id", cid)
                    rep = evaluate_enhance_and_reforge(
                        [batch_item],
                        self.catalog,
                        min_level=0,
                        min_enhance=0,
                        max_enhance=14,
                        top_n=10,
                        account_profile=prof,
                    )
                    in_spd = any(x["id"] == cid for x in rep["enhance_speed_top"])
                    in_stop = any(x["id"] == cid for x in rep["enhance_stoploss_top"])
                    in_mr = any(x["id"] == cid for x in rep["enhance_manual_review_top"])
                    in_norm = any(x["id"] == cid for x in rep["enhance_normal_top"])
                    if exp["verdict_prefix"] == "🔥":
                        self.assertTrue(in_spd, f"{cid}: expected in enhance_speed_top")
                        self.assertFalse(in_stop, f"{cid}: speed piece must not be in enhance_stoploss_top")
                    elif exp["verdict_prefix"] == "❌":
                        self.assertTrue(in_stop and not in_spd, f"{cid}: expected in enhance_stoploss_top")
                    elif exp["verdict_prefix"] in ("✅", "💎"):
                        self.assertTrue(in_norm, f"{cid}: expected in enhance_normal_top")
                        self.assertFalse(in_stop)
                    elif exp["verdict_prefix"] == "⚠️":
                        self.assertTrue(in_mr or in_norm, f"{cid}: expected in manual_review or normal_top")
                        self.assertFalse(in_stop)

    def test_v22_p0_p1_regressions_dual_mod_lv88_k8_lv81_84_scarce_k_and_counts(self) -> None:
        # 1) Dual Mod Gem table (Lv88 unreforged vs Lv90 reforged) & rolls=6 & explicit allow_speed_target
        lv88_helm = _make_item(
            "v22-lv88-mod",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=88,
            enhance=15,
            main_type="Health",
            main_val=2835,
            substats=[
                {"type": "AttackPercent", "value": 24, "rolls": 3},
                {"type": "CriticalHitChancePercent", "value": 12, "rolls": 2},
                {"type": "Speed", "value": 12, "rolls": 3},
                {"type": "Attack", "value": 45, "rolls": 1},
            ],
        )
        mp88 = recommend_mod_gem(lv88_helm)
        self.assertEqual(mp88["range_tier"], "unreforged")
        self.assertEqual(mp88["expected_range"], [4, 7])
        self.assertAlmostEqual(mp88["expected_value"], 5.5, places=1)
        self.assertTrue(mp88["recommended"])

        # Speed target blocked by default, allowed when allow_speed_target=True
        no_spd_helm = _make_item(
            "v22-no-spd-target",
            gear="Helmet",
            set_name="DestructionSet",
            rank="Epic",
            level=90,
            enhance=15,
            main_type="Health",
            main_val=2835,
            substats=[
                {"type": "AttackPercent", "value": 24, "rolls": 3},
                {"type": "CriticalHitChancePercent", "value": 12, "rolls": 2},
                {"type": "CriticalHitDamagePercent", "value": 20, "rolls": 3},
                {"type": "Health", "value": 200, "rolls": 1},
            ],
        )
        mp_default = recommend_mod_gem(no_spd_helm)
        self.assertNotEqual(mp_default["target_stat"], "Speed")
        mp_allow_spd = recommend_mod_gem(no_spd_helm, allow_speed_target=True)
        self.assertEqual(mp_allow_spd["target_stat"], "Speed")
        self.assertTrue(mp_allow_spd["recommended"])

        # 2) Lv90+15 K8 single-stat 29% CD protected from retirement; Lv82+15 low GS retired (no Lv81-84 black hole)
        lv90_k8_cd = _make_item(
            "v22-lv90-k8-cd29",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Epic",
            level=90,
            enhance=15,
            substats=[
                {"type": "CriticalHitDamagePercent", "value": 29, "rolls": 5},
                {"type": "Attack", "value": 40, "rolls": 1},
                {"type": "Health", "value": 180, "rolls": 1},
                {"type": "EffectivenessPercent", "value": 6, "rolls": 1},
            ],
        )
        lv82_low_p15 = _make_item(
            "v22-lv82-p15-low",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Epic",
            level=82,
            enhance=15,
            substats=[
                {"type": "AttackPercent", "value": 18, "rolls": 3},
                {"type": "HealthPercent", "value": 12, "rolls": 2},
                {"type": "DefensePercent", "value": 10, "rolls": 2},
                {"type": "EffectivenessPercent", "value": 6, "rolls": 1},
            ],
        )
        # 3) Lv88 +0 single-flat split & <31.0 intercepted in batch evaluator too
        lv88_sf_split = _make_item(
            "v22-lv88-sf-split",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Epic",
            level=88,
            enhance=0,
            substats=[
                {"type": "EffectResistancePercent", "value": 7, "rolls": 1},
                {"type": "AttackPercent", "value": 8, "rolls": 1},
                {"type": "Defense", "value": 34, "rolls": 1},
                {"type": "CriticalHitDamagePercent", "value": 5, "rolls": 1},
            ],
        )
        # 4) Stoploss +9 piece must NEVER have high_mod_potential=True
        stoploss_p9 = _make_item(
            "v22-stoploss-p9",
            gear="Helmet",
            set_name="SpeedSet",
            rank="Epic",
            level=85,
            enhance=9,
            main_type="Health",
            main_val=1800,
            substats=[
                {"type": "AttackPercent", "value": 10, "rolls": 2},
                {"type": "CriticalHitChancePercent", "value": 8, "rolls": 2},
                {"type": "Speed", "value": 6, "rolls": 2},
                {"type": "Attack", "value": 40, "rolls": 1},
            ],
        )
        # 5) Scarce set K1 at ES=55.0 (yellow 56.0 - scarce_tol 1.0) rescued by K1 in both single & batch
        scarce_k1 = _make_item(
            "v22-scarce-k1-tol",
            gear="Weapon",
            set_name="RageSet",
            rank="Epic",
            level=85,
            enhance=9,
            substats=[
                {"type": "AttackPercent", "value": 16, "rolls": 3},
                {"type": "CriticalHitDamagePercent", "value": 12, "rolls": 2},
                {"type": "HealthPercent", "value": 5, "rolls": 1},
                {"type": "DefensePercent", "value": 5, "rolls": 1},
            ],
        )
        ev_k1 = evaluate_piece(scarce_k1, set_counts={"RageSet": 5}, slot_set_counts={("RageSet", "Weapon"): 1})
        self.assertTrue(ev_k1["verdict"].startswith("💎"), ev_k1["verdict"])
        self.assertTrue(any("K1" in a for a in ev_k1["archetypes"]))

        ev_k8 = evaluate_piece(lv90_k8_cd)
        self.assertTrue(ev_k8["verdict"].startswith("💎"), ev_k8["verdict"])

        prof_scarce = build_account_profile([], catalog=self.catalog, stage_override="mid_late")
        prof_scarce["calibrated"] = True
        prof_scarce["_set_counts"] = {"SpeedSet": 120, "RageSet": 5}
        prof_scarce["_slot_set_counts"] = {("SpeedSet", "Weapon"): 20, ("SpeedSet", "Helmet"): 20, ("RageSet", "Weapon"): 1}
        rep = evaluate_enhance_and_reforge(
            [lv90_k8_cd, lv82_low_p15, lv88_sf_split, stoploss_p9, scarce_k1],
            self.catalog,
            top_n=50,
            account_profile=prof_scarce,
        )
        retire_ids = {x["id"] for x in rep["plus15_retire_top"]}
        stop_by_id = {x["id"]: x for x in rep["enhance_stoploss_top"]}
        norm_by_id = {x["id"]: x for x in rep["enhance_normal_top"]}
        self.assertNotIn("v22-lv90-k8-cd29", retire_ids)
        self.assertIn("v22-lv82-p15-low", retire_ids)
        self.assertIn("v22-lv88-sf-split", stop_by_id)
        self.assertIn("v22-stoploss-p9", stop_by_id)
        self.assertFalse(stop_by_id["v22-stoploss-p9"]["mod_advice"]["recommended"])
        self.assertFalse(stop_by_id["v22-stoploss-p9"]["mod_advice"]["high_mod_potential"])
        self.assertIn("v22-scarce-k1-tol", norm_by_id)
        self.assertIn("K1", norm_by_id["v22-scarce-k1-tol"]["k_rules"])

        # 6) include_equipped=False must not count equipped items in locked_items_count / esh1_lv78_corrected_count
        eq_locked_esh = _make_item(
            "v22-eq-locked-esh",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Epic",
            level=56,
            enhance=15,
            main_type="Attack",
            main_val=475,
            substats=[{"type": "AttackPercent", "value": 20, "rolls": 3}],
            equipped_by_id="h1",
            equipped_by_name="Sigret",
            extra={"code": "esh1_eq", "locked": True},
        )
        free_unlocked = _make_item(
            "v22-free-unlocked",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Epic",
            level=85,
            enhance=0,
            substats=[{"type": "AttackPercent", "value": 8, "rolls": 1}],
        )
        rep_un = evaluate_enhance_and_reforge(
            [eq_locked_esh, free_unlocked],
            self.catalog,
            include_equipped=False,
        )
        self.assertEqual(rep_un["summary"]["total_items_scanned"], 1)
        self.assertEqual(rep_un["summary"]["total_items_in_inventory"], 2)
        self.assertEqual(rep_un["summary"]["locked_items_count"], 0)
        self.assertEqual(rep_un["summary"]["total_locked_items_count"], 1)
        self.assertEqual(rep_un["summary"]["esh1_lv78_corrected_count"], 0)
        self.assertEqual(rep_un["summary"]["total_esh1_lv78_corrected_count"], 1)

    def test_post_track_b_miss_synergy_checks_epic_and_heroic(self) -> None:
        # 1) 红装 +3/+6/+9/+12 赌速失手且无固值四不像（无跨界/K8）-> 普通套止损，稀缺/未知套观察
        for enh, subs in (
            (
                3,
                [
                    {"type": "EffectivenessPercent", "value": 8},
                    {"type": "EffectResistancePercent", "value": 8},
                    {"type": "AttackPercent", "value": 14},
                    {"type": "CriticalHitChancePercent", "value": 5},
                ],
            ),
            (
                6,
                [
                    {"type": "EffectivenessPercent", "value": 8},
                    {"type": "EffectResistancePercent", "value": 8},
                    {"type": "AttackPercent", "value": 14},
                    {"type": "CriticalHitChancePercent", "value": 10},
                ],
            ),
            (
                9,
                [
                    {"type": "EffectivenessPercent", "value": 8},
                    {"type": "EffectResistancePercent", "value": 8},
                    {"type": "AttackPercent", "value": 20},
                    {"type": "CriticalHitChancePercent", "value": 12},
                ],
            ),
            (
                12,
                [
                    {"type": "EffectivenessPercent", "value": 8},
                    {"type": "EffectResistancePercent", "value": 8},
                    {"type": "AttackPercent", "value": 20},
                    {"type": "CriticalHitChancePercent", "value": 15},
                ],
            ),
        ):
            it_split = _make_item(
                f"af-epic-split-{enh}",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=enh,
                main_type="Speed",
                main_val=20,
                substats=subs,
            )
            res_norm = evaluate_piece(it_split, set_counts={"SpeedSet": 200})
            self.assertTrue(res_norm["verdict"].startswith("❌"), res_norm["verdict"])
            self.assertIn("四不像", res_norm["verdict"])

            it_scar = dict(it_split, id=f"af-epic-scar-{enh}", set="TorrentSet")
            res_scar = evaluate_piece(it_scar, set_counts={"TorrentSet": 15})
            self.assertTrue(res_scar["verdict"].startswith("⚠️"), res_scar["verdict"])
            self.assertIn("稀缺套观察", res_scar["verdict"])

            it_unk = dict(it_split, id=f"af-epic-unk-{enh}", set="FutureUnknownSet")
            res_unk = evaluate_piece(it_unk, set_counts={"FutureUnknownSet": 1})
            self.assertTrue(res_unk["verdict"].startswith("⚠️"), res_unk["verdict"])
            self.assertIn("未知新套装", res_unk["verdict"])

        # 2) 红装 +3/+6 具备 3 条同向协同（防%+爆伤%+速）+ 1 条未跳抗性 -> p0_syn=True，绝不误杀
        it_coh3_plus1 = _make_item(
            "af-epic-coh3-plus1",
            gear="Helmet",
            set_name="PenetrationSet",
            rank="Epic",
            level=85,
            enhance=6,
            main_type="Health",
            main_val=1200,
            substats=[
                {"type": "DefensePercent", "value": 15},
                {"type": "CriticalHitDamagePercent", "value": 14},
                {"type": "Speed", "value": 4},
                {"type": "EffectResistancePercent", "value": 6},
            ],
        )
        res_coh = evaluate_piece(it_coh3_plus1, set_counts={"PenetrationSet": 200})
        self.assertTrue(res_coh["verdict"].startswith("✅"), res_coh["verdict"])

        # 3) 红装 +9 词条偏散但命中 K8 单条极值（如 28% 攻击）-> 绝不误杀
        it_epic_k8 = _make_item(
            "af-epic-k8",
            gear="Boots",
            set_name="SpeedSet",
            rank="Epic",
            level=85,
            enhance=9,
            main_type="Speed",
            main_val=30,
            substats=[
                {"type": "AttackPercent", "value": 28},
                {"type": "EffectivenessPercent", "value": 6},
                {"type": "EffectResistancePercent", "value": 6},
                {"type": "CriticalHitChancePercent", "value": 4},
            ],
        )
        res_k8 = evaluate_piece(it_epic_k8, set_counts={"SpeedSet": 200})
        self.assertFalse(res_k8["verdict"].startswith("❌"), res_k8["verdict"])
        self.assertTrue(any("K8" in a for a in res_k8["archetypes"]), res_k8["archetypes"])

        # 4) 紫装 +3/+6 赌速失手（含固值或 3 条未同向协同）-> 普通套止损，稀缺/未知套观察
        it_h_uncoh = _make_item(
            "af-heroic-uncoh-6",
            gear="Armor",
            set_name="SpeedSet",
            rank="Heroic",
            level=85,
            enhance=6,
            main_type="Defense",
            main_val=150,
            substats=[
                {"type": "HealthPercent", "value": 14},
                {"type": "CriticalHitChancePercent", "value": 9},
                {"type": "EffectResistancePercent", "value": 8},
            ],
        )
        res_h_norm = evaluate_piece(it_h_uncoh, set_counts={"SpeedSet": 200})
        self.assertTrue(res_h_norm["verdict"].startswith("❌"), res_h_norm["verdict"])
        self.assertIn("紫装+6", res_h_norm["verdict"])

        it_h_flat = _make_item(
            "af-heroic-flat-3",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Heroic",
            level=85,
            enhance=3,
            main_type="Attack",
            main_val=200,
            substats=[
                {"type": "AttackPercent", "value": 15},
                {"type": "CriticalHitDamagePercent", "value": 7},
                {"type": "Health", "value": 200},
            ],
        )
        res_h_flat = evaluate_piece(it_h_flat, set_counts={"SpeedSet": 200})
        self.assertTrue(res_h_flat["verdict"].startswith("❌"), res_h_flat["verdict"])
        self.assertIn("含固定值副词条", res_h_flat["verdict"])

        it_h_scar = dict(it_h_uncoh, id="af-heroic-scar-6", set="TorrentSet")
        res_h_scar = evaluate_piece(it_h_scar, set_counts={"TorrentSet": 15})
        self.assertTrue(res_h_scar["verdict"].startswith("⚠️"), res_h_scar["verdict"])
        self.assertIn("稀缺套观察", res_h_scar["verdict"])

        it_h_unk = dict(it_h_uncoh, id="af-heroic-unk-6", set="FutureUnknownSet")
        res_h_unk = evaluate_piece(it_h_unk, set_counts={"FutureUnknownSet": 1})
        self.assertTrue(res_h_unk["verdict"].startswith("⚠️"), res_h_unk["verdict"])
        self.assertIn("未知新套装", res_h_unk["verdict"])

        # 5) 紫装 +9 10 速高基速半成品（词条偏散、未达 12 速轨道 B）-> 保护为 ⚠️黄灯观望，绝不误杀
        it_h_p9_10spd = _make_item(
            "af-heroic-p9-10spd",
            gear="Weapon",
            set_name="SpeedSet",
            rank="Heroic",
            level=85,
            enhance=9,
            main_type="Attack",
            main_val=300,
            substats=[
                {"type": "Speed", "value": 10},
                {"type": "EffectivenessPercent", "value": 8},
                {"type": "EffectResistancePercent", "value": 8},
            ],
        )
        res_h_p9 = evaluate_piece(it_h_p9_10spd, set_counts={"SpeedSet": 200})
        self.assertTrue(res_h_p9["verdict"].startswith("⚠️"), res_h_p9["verdict"])
        self.assertIn("高基速10速", res_h_p9["verdict"])

        # 6) 批量评估入口 evaluate_enhance_and_reforge 同步一致校验
        prof = build_account_profile([], catalog=self.catalog, stage_override="mid_late")
        prof["calibrated"] = True
        prof["_set_counts"] = {"SpeedSet": 200, "PenetrationSet": 200, "TorrentSet": 15}
        prof["_slot_set_counts"] = {
            ("SpeedSet", "Boots"): 30,
            ("SpeedSet", "Armor"): 30,
            ("SpeedSet", "Weapon"): 30,
            ("PenetrationSet", "Helmet"): 30,
            ("TorrentSet", "Boots"): 2,
            ("TorrentSet", "Armor"): 2,
        }
        batch_items = [
            _make_item(
                "af-batch-epic-split-6",
                gear="Boots",
                set_name="SpeedSet",
                rank="Epic",
                level=85,
                enhance=6,
                main_type="Speed",
                main_val=20,
                substats=[
                    {"type": "EffectivenessPercent", "value": 8},
                    {"type": "EffectResistancePercent", "value": 8},
                    {"type": "AttackPercent", "value": 14},
                    {"type": "CriticalHitChancePercent", "value": 10},
                ],
            ),
            it_coh3_plus1,
            it_h_uncoh,
            it_h_scar,
            it_h_p9_10spd,
        ]
        rep = evaluate_enhance_and_reforge(
            batch_items,
            self.catalog,
            min_level=0,
            min_enhance=0,
            max_enhance=14,
            top_n=20,
            account_profile=prof,
        )
        stop_ids = {x["id"] for x in rep["enhance_stoploss_top"]}
        mr_ids = {x["id"] for x in rep["enhance_manual_review_top"]}
        norm_ids = {x["id"] for x in rep["enhance_normal_top"]}
        self.assertIn("af-batch-epic-split-6", stop_ids)
        self.assertIn("af-heroic-uncoh-6", stop_ids)
        self.assertIn("af-heroic-scar-6", mr_ids)
        self.assertIn("af-epic-coh3-plus1", norm_ids)
        self.assertIn("af-heroic-p9-10spd", norm_ids)
        self.assertNotIn("af-heroic-p9-10spd", stop_ids)

    def test_eus_code_non_reforgeable_and_code_material_detection(self) -> None:
        # 1) 深渊 85 吸血套等 eus* 特殊唯一装：无 name 或 name="Unknown" 时必须判定不可重铸
        for code_val, gear, main_type, main_val in (
            ("eus6w", "Weapon", "Attack", 500),
            ("eus6h", "Helmet", "Health", 2700),
            (" EUS6W ", "Weapon", "Attack", 500),
        ):
            raw_no_name = {
                "id": f"abyss-{code_val.strip().lower()}",
                "code": code_val,
                "gear": gear,
                "set": "LifestealSet",
                "rank": "Epic",
                "level": 85,
                "enhance": 15,
                "main": {"type": main_type, "value": main_val},
                "substats": [
                    {"type": "AttackPercent", "value": 24, "rolls": 4},
                    {"type": "Speed", "value": 12, "rolls": 3},
                    {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
                    {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
                ],
            }
            self.assertFalse(is_reforgeable(raw_no_name))
            self.assertFalse(is_reforgeable_now(raw_no_name))

            raw_unknown = dict(raw_no_name, name="Unknown")
            self.assertFalse(is_reforgeable(raw_unknown))
            self.assertFalse(is_reforgeable_now(raw_unknown))

            aug = augment_item(copy.deepcopy(raw_no_name))
            self.assertEqual(aug["reforgeable"], 0)
            self.assertEqual(aug["upgradeable"], 0)
            self.assertEqual(aug["main"]["reforgedValue"], main_val)
            self.assertEqual(aug["reforgedWss"], aug["wss"])
            self.assertEqual(aug["reforgedStats"], aug["augmentedStats"])
            for sub in aug["substats"]:
                self.assertEqual(sub["reforgedValue"], sub["value"])

        # 2) 普通 Lv85+15 讨伐/炼制/异界装（无 name）仍可正常重铸，且 _detect_material 按 code 准确归类
        self.assertEqual(_detect_material({"code": "eal85w"}, "Weapon", False), "Conversion")
        self.assertEqual(_detect_material({"code": "EAL85A_U", "name": "Unknown"}, "Armor", True), "Conversion")
        self.assertEqual(_detect_material({"code": "ecp6h"}, "Helmet", False), "Otherworld")
        self.assertEqual(_detect_material({"code": "ecp6r_chaos"}, "Ring", False), "Otherworld")
        self.assertEqual(_detect_material({"code": "custom_chaos"}, "Boots", False), "Otherworld")
        for prefix in ("ecw6", "edw6", "ecg6", "edg6", "ecb6", "edb6", "ecq6", "edq6", "ecd6", "edd6"):
            self.assertEqual(
                _detect_material({"code": f"{prefix}w"}, "Weapon", False),
                "Hunt",
                f"prefix {prefix} must resolve to Hunt",
            )
        self.assertEqual(_detect_material({"code": "eus6w"}, "Weapon", False), "Unknown")

        # 3) 端到端通过 augment_item + evaluate_enhance_and_reforge：eus6* 不进重铸榜，eal85/ecp6/ecw6 材质正确
        normal_subs = [
            {"type": "AttackPercent", "value": 24, "rolls": 4},
            {"type": "Speed", "value": 12, "rolls": 3},
            {"type": "CriticalHitChancePercent", "value": 10, "rolls": 2},
            {"type": "CriticalHitDamagePercent", "value": 7, "rolls": 1},
        ]
        eus_w = augment_item(
            {
                "id": "eus6w-no-reforge",
                "code": "eus6w",
                "gear": "Weapon",
                "set": "LifestealSet",
                "rank": "Epic",
                "level": 85,
                "enhance": 15,
                "main": {"type": "Attack", "value": 500},
                "substats": copy.deepcopy(normal_subs),
            }
        )
        conv_w = augment_item(
            {
                "id": "eal85w-conv",
                "code": "eal85w",
                "gear": "Weapon",
                "set": "SpeedSet",
                "rank": "Epic",
                "level": 85,
                "enhance": 15,
                "main": {"type": "Attack", "value": 500},
                "substats": copy.deepcopy(normal_subs),
            }
        )
        hunt_w = augment_item(
            {
                "id": "ecw6w-hunt",
                "code": "ecw6w",
                "gear": "Weapon",
                "set": "SpeedSet",
                "rank": "Epic",
                "level": 85,
                "enhance": 15,
                "main": {"type": "Attack", "value": 500},
                "substats": copy.deepcopy(normal_subs),
            }
        )
        chaos_h = augment_item(
            {
                "id": "ecp6h-chaos",
                "code": "ecp6h_chaos",
                "gear": "Helmet",
                "set": "PenetrationSet",
                "rank": "Epic",
                "level": 85,
                "enhance": 15,
                "main": {"type": "Health", "value": 2700},
                "substats": copy.deepcopy(normal_subs),
            }
        )
        self.assertTrue(is_reforgeable_now(conv_w))
        self.assertTrue(is_reforgeable_now(hunt_w))
        self.assertEqual(conv_w["reforgeable"], 1)
        self.assertEqual(hunt_w["reforgeable"], 1)

        rep = evaluate_enhance_and_reforge([eus_w, conv_w, hunt_w, chaos_h], self.catalog, top_n=20)
        ref_by_id = {x["id"]: x for x in rep["reforge_top"]}
        self.assertNotIn("eus6w-no-reforge", ref_by_id)
        self.assertIn("eal85w-conv", ref_by_id)
        self.assertEqual(ref_by_id["eal85w-conv"]["material"], "Conversion")
        self.assertIn("ecw6w-hunt", ref_by_id)
        self.assertEqual(ref_by_id["ecw6w-hunt"]["material"], "Hunt")
        self.assertIn("ecp6h-chaos", ref_by_id)
        self.assertEqual(ref_by_id["ecp6h-chaos"]["material"], "Otherworld")


if __name__ == "__main__":
    unittest.main()
