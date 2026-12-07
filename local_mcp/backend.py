"""Managed HTTP client and headless Java launcher for Fribbels `backend.jar`."""

from __future__ import annotations

import atexit
import json
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

from local_mcp.config import RuntimeConfig, probe_java_version
from local_mcp.i18n import GameCatalog


class BackendError(RuntimeError):
    """Raised when communicating with or launching Fribbels Java backend fails."""


class FribbelsBackendClient:
    """Zero-dependency HTTP client for `backend.jar` (localhost:8130)."""

    def __init__(self, config: RuntimeConfig, catalog: GameCatalog) -> None:
        self.config = config
        self.catalog = catalog
        self._managed_proc: subprocess.Popen[str] | None = None
        self._initialized_game_data = False
        atexit.register(self.stop_managed)

    @property
    def is_managed_running(self) -> bool:
        return self._managed_proc is not None and self._managed_proc.poll() is None

    def post(self, path: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        url = f"{self.config.backend_url}{path}"
        body_bytes = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        eff_timeout = timeout if timeout is not None else self.config.http_timeout
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return raw
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            raise BackendError(f"HTTP {exc.code} calling {path}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise BackendError(f"Cannot connect to Fribbels backend at {url}: {exc.reason}") from exc
        except Exception as exc:
            raise BackendError(f"Backend request failed for {path}: {exc}") from exc

    def is_alive(self, *, timeout: float = 1.5) -> bool:
        try:
            res = self.post("/optimization/inProgress", {}, timeout=timeout)
            return isinstance(res, dict) and "inProgress" in res
        except BackendError:
            return False

    def ensure_running(self, *, auto_start: bool = True, startup_timeout: float = 25.0) -> dict[str, Any]:
        """Reuse an already running Fribbels backend or spawn headless `backend.jar`."""
        if self.is_alive():
            reused = not self.is_managed_running
            self._ensure_game_data_initialized()
            return {"running": True, "reused": reused, "managed_pid": self._managed_proc.pid if self.is_managed_running else None}

        if not auto_start:
            return {"running": False, "reused": False, "managed_pid": None}

        java_bin = self.config.java_bin
        jar_path = self.config.backend_jar
        if java_bin is None or not java_bin.is_file():
            raise BackendError(
                "Java runtime not found. Set FRIBBELS_JAVA_BIN or JAVA_HOME to a 64-bit Java 8 executable."
            )
        if jar_path is None or not jar_path.is_file():
            raise BackendError(
                f"Fribbels backend.jar not found (checked {jar_path}). Set FRIBBELS_BACKEND_JAR or FRIBBELS_INSTALL_DIR."
            )

        creationflags = 0
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            creationflags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]

        cmd = [str(java_bin), f"-Xmx{self.config.max_ram_gb}G", "-jar", str(jar_path)]
        try:
            self._managed_proc = subprocess.Popen(
                cmd,
                cwd=str(self.config.repo_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except Exception as exc:
            raise BackendError(f"Failed to launch backend.jar ({cmd}): {exc}") from exc

        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self._managed_proc.poll() is not None:
                err_tail = ""
                if self._managed_proc.stderr:
                    err_tail = self._managed_proc.stderr.read()[:600]
                code = self._managed_proc.returncode
                self._managed_proc = None
                raise BackendError(f"backend.jar exited prematurely (code {code}): {err_tail}")
            if self.is_alive(timeout=1.0):
                self._initialized_game_data = False
                self._ensure_game_data_initialized()
                return {"running": True, "reused": False, "managed_pid": self._managed_proc.pid}
            time.sleep(0.25)

        self.stop_managed()
        raise BackendError(f"Timed out waiting {startup_timeout}s for backend.jar on {self.config.backend_url}")

    def _ensure_game_data_initialized(self) -> None:
        if self._initialized_game_data:
            return
        # Probe whether base stats are already loaded (e.g. user's running Fribbels desktop app)
        needs_init = True
        try:
            probe = self.post("/heroes/getBaseStats", {"id": "Ras"}, timeout=3.0)
            if isinstance(probe, dict) and probe.get("heroStats"):
                needs_init = False
        except BackendError:
            needs_init = True

        if needs_init:
            self.set_settings(setting_gpu=self.config.enable_gpu)
            self.set_artifact_stats(self.catalog.build_artifact_stats_payload())
            self.set_base_stats(self.catalog.build_base_stats_payload())
        self._initialized_game_data = True

    def stop_managed(self) -> bool:
        """Terminate headless backend.jar ONLY if this client launched it."""
        proc = self._managed_proc
        self._managed_proc = None
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            if proc.stderr:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
        return True

    def java_info(self) -> dict[str, Any]:
        return probe_java_version(self.config.java_bin)

    # --- Native Fribbels API methods ---
    def set_settings(
        self,
        *,
        setting_gpu: bool = False,
        setting_unlock_on_unequip: bool = False,
        setting_rage_set: bool = True,
        setting_pen_set: bool = True,
        setting_max_results: int = 5_000_000,
        setting_pen_defense: int = 1500,
    ) -> Any:
        return self.post(
            "/system/setSettings",
            {
                "settingGpu": setting_gpu,
                "settingUnlockOnUnequip": setting_unlock_on_unequip,
                "settingRageSet": setting_rage_set,
                "settingPenSet": setting_pen_set,
                "settingMaxResults": setting_max_results,
                "settingPenDefense": setting_pen_defense,
            },
        )

    def interrupt(self) -> Any:
        return self.post("/system/interrupt", {})

    def set_base_stats(self, payload: dict[str, Any]) -> Any:
        return self.post("/heroes/setBaseStats", payload)

    def set_artifact_stats(self, payload: dict[str, Any]) -> Any:
        return self.post("/heroes/setArtifactStats", payload)

    def set_items(self, items: list[dict[str, Any]]) -> Any:
        return self.post("/items/setItems", {"items": items})

    def get_all_items(self) -> list[dict[str, Any]]:
        res = self.post("/items/getAllItems", {})
        if isinstance(res, dict):
            return list(res.get("items") or [])
        return []

    def get_items_by_ids(self, item_ids: list[str]) -> list[dict[str, Any]]:
        res = self.post("/items/getItemsByIds", {"ids": item_ids})
        if isinstance(res, dict):
            return [x for x in (res.get("items") or []) if x is not None]
        return []

    def merge_items(self, items: list[dict[str, Any]], enhance_limit: int = 0) -> Any:
        return self.post("/items/mergeItems", {"items": items, "enhanceLimit": int(enhance_limit)})

    def merge_heroes(
        self,
        items: list[dict[str, Any]],
        merge_heroes: list[dict[str, Any]],
        enhance_limit: int = 0,
        hero_filter: str = "optimizer",
    ) -> Any:
        return self.post(
            "/items/mergeHeroes",
            {
                "items": items,
                "mergeHeroes": merge_heroes,
                "enhanceLimit": int(enhance_limit),
                "heroFilter": hero_filter,
            },
        )

    def lock_items(self, item_ids: list[str]) -> Any:
        return self.post("/items/lockItems", {"ids": item_ids})

    def unlock_items(self, item_ids: list[str]) -> Any:
        return self.post("/items/unlockItems", {"ids": item_ids})

    def set_heroes(self, heroes: list[dict[str, Any]]) -> Any:
        return self.post("/heroes/setHeroes", {"heroes": heroes})

    def add_heroes(self, heroes: list[dict[str, Any]]) -> Any:
        return self.post("/heroes/addHeroes", {"heroes": heroes})

    def get_all_heroes(self, *, use_reforge_stats: bool = False) -> list[dict[str, Any]]:
        res = self.post("/heroes/getAllHeroes", {"useReforgeStats": bool(use_reforge_stats)})
        if isinstance(res, dict):
            return list(res.get("heroes") or [])
        return []

    def get_hero_by_id(self, hero_id: str, *, use_reforge_stats: bool = False) -> dict[str, Any]:
        res = self.post("/heroes/getHeroById", {"id": hero_id, "useReforgeStats": bool(use_reforge_stats)})
        return res if isinstance(res, dict) else {}

    def equip_items_on_hero(self, hero_id: str, item_ids: list[str], *, use_reforge_stats: bool = False) -> dict[str, Any]:
        res = self.post(
            "/heroes/equipItemsOnHero",
            {"heroId": hero_id, "itemIds": item_ids, "useReforgeStats": bool(use_reforge_stats)},
        )
        return res if isinstance(res, dict) else {}

    def unequip_items(self, item_ids: list[str]) -> Any:
        return self.post("/heroes/unequipItems", {"ids": item_ids})

    def unequip_hero_by_id(self, hero_id: str) -> Any:
        return self.post("/heroes/unequipHeroById", {"id": hero_id})

    def add_build(self, hero_id: str, build: dict[str, Any]) -> Any:
        return self.post("/heroes/addBuild", {"heroId": hero_id, "build": build})

    def remove_build(self, hero_id: str, build: dict[str, Any]) -> Any:
        return self.post("/heroes/removeBuild", {"heroId": hero_id, "build": build})

    def prepare_execution(self) -> str:
        res = self.post("/optimization/prepareExecution", {})
        if not isinstance(res, str) or not res.strip():
            raise BackendError(f"Unexpected prepareExecution response: {res!r}")
        return res.strip()

    def delete_execution(self, execution_id: str) -> Any:
        return self.post("/optimization/deleteExecution", {"id": execution_id})

    def submit_optimization_request(self, request: dict[str, Any], *, timeout: float = 300.0) -> dict[str, Any]:
        res = self.post("/optimization/optimizationRequest", request, timeout=timeout)
        if not isinstance(res, dict):
            raise BackendError(f"Unexpected optimizationRequest response: {res!r}")
        return res

    def get_result_rows(
        self,
        *,
        execution_id: str,
        hero_id: str,
        start_row: int = 0,
        end_row: int = 10,
        sort_column: str = "score",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        payload = {
            "executionId": execution_id,
            "startRow": int(start_row),
            "endRow": int(end_row),
            "sortColumn": sort_column,
            "sortOrder": sort_order,
            "optimizationRequest": {"heroId": hero_id},
        }
        res = self.post("/optimization/getResultRows", payload)
        if not isinstance(res, dict):
            raise BackendError(f"Unexpected getResultRows response: {res!r}")
        return res

    def get_progress(self) -> dict[str, Any]:
        res = self.post("/optimization/getProgress", {})
        return res if isinstance(res, dict) else {}

    def in_progress(self) -> bool:
        res = self.post("/optimization/inProgress", {})
        return bool(res.get("inProgress")) if isinstance(res, dict) else False
