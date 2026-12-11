"""Shared cross-engine gear_eval discovery and loader for tests_mcp.

Priority order:
1. ``E7_GEAR_EVAL_PATH`` environment variable (explicit file override)
2. Installed package ``e7_ops_engine.rules.gear_eval``
3. Sibling repository ``../e7-ops-engine/src/e7_ops_engine/rules/gear_eval.py``
4. Legacy fallback ``../weicoz-skills/skills/weicoz-epic-seven/scripts/gear_eval.py``
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

PACKAGE_MODULE = "e7_ops_engine.rules.gear_eval"
_SIBLING_E7_REL = Path("e7-ops-engine") / "src" / "e7_ops_engine" / "rules" / "gear_eval.py"
_LEGACY_SKILL_REL = Path("weicoz-skills") / "skills" / "weicoz-epic-seven" / "scripts" / "gear_eval.py"


@dataclass(frozen=True)
class GearEvalSource:
    kind: Literal["package", "file"]
    origin: Literal["env", "package", "sibling_e7_ops_engine", "legacy_weicoz_skills"]
    module_name: str | None = None
    path: Path | None = None


def _sibling_repo_roots(repo_root: Path) -> tuple[Path, ...]:
    root = repo_root.resolve()
    roots: list[Path] = [root.parent]
    dot_git = root / ".git"
    if dot_git.is_file():
        try:
            for line in dot_git.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("gitdir:"):
                    raw_dir = line.split(":", 1)[1].strip()
                    gitdir = Path(raw_dir)
                    if not gitdir.is_absolute():
                        gitdir = (root / gitdir).resolve()
                    else:
                        gitdir = gitdir.resolve()
                    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                        main_parent = gitdir.parent.parent.parent.parent
                        if main_parent not in roots:
                            roots.append(main_parent)
                    break
        except OSError:
            pass
    return tuple(roots)


def discover_gear_eval(repo_root: Path) -> GearEvalSource | None:
    """Locate the cross-engine reference gear_eval implementation by priority."""
    env_p = os.environ.get("E7_GEAR_EVAL_PATH", "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        if p.is_file():
            return GearEvalSource(kind="file", origin="env", path=p.resolve())

    try:
        spec = importlib.util.find_spec(PACKAGE_MODULE)
    except (ImportError, ModuleNotFoundError, ValueError):
        spec = None
    if spec is not None:
        origin_path = (
            Path(spec.origin).resolve()
            if spec.origin and spec.origin not in ("built-in", "frozen")
            else None
        )
        return GearEvalSource(
            kind="package",
            origin="package",
            module_name=PACKAGE_MODULE,
            path=origin_path,
        )

    sibling_roots = _sibling_repo_roots(repo_root)
    for base in sibling_roots:
        cand = base / _SIBLING_E7_REL
        if cand.is_file():
            return GearEvalSource(kind="file", origin="sibling_e7_ops_engine", path=cand.resolve())

    for base in sibling_roots:
        cand = base / _LEGACY_SKILL_REL
        if cand.is_file():
            return GearEvalSource(kind="file", origin="legacy_weicoz_skills", path=cand.resolve())

    return None


def load_gear_eval_module(source: GearEvalSource) -> Any:
    """Load the discovered gear_eval module, supporting both package and file sources."""
    if source.kind == "package":
        return importlib.import_module(source.module_name or PACKAGE_MODULE)

    if source.path is None:
        raise RuntimeError(f"Missing file path for gear_eval source: {source}")

    script_path = source.path.resolve()
    if (
        script_path.parent.name == "rules"
        and len(script_path.parents) >= 3
        and script_path.parents[1].name == "e7_ops_engine"
        and (script_path.parents[1] / "__init__.py").is_file()
    ):
        src_root = str(script_path.parents[2])
        if src_root not in sys.path:
            sys.path.insert(0, src_root)

    digest = hashlib.sha256(str(script_path).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_external_e7_gear_eval_{digest}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]

    spec = importlib.util.spec_from_file_location(mod_name, str(script_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load spec from {script_path}")
    mod = importlib.util.module_from_spec(spec)
    # Register in sys.modules before exec_module so @dataclass resolves cls.__module__
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod
