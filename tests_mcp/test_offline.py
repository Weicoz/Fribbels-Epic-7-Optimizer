"""Offline unit tests for Fribbels local MCP, CLI, guardrails, evaluator, and upstream sync.

Runs with zero external dependencies and without launching Java or touching user saves.
"""

from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from local_mcp.augmenter import augment_item, is_live_export_payload
from local_mcp.cli import main as cli_main
from local_mcp.config import ROOT_DIR, RuntimeConfig
from local_mcp.evaluator import evaluate_enhance_and_reforge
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
) -> dict[str, Any]:
    raw = {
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


if __name__ == "__main__":
    unittest.main()
