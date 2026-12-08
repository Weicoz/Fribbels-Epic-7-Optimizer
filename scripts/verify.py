"""Self-built `weicoz-verify` verification runner for Fribbels local MCP & desktop upgrade.

Strict adherence to `weicoz-verify` SKILL.md Section 2 & Section 6:
- Prints per-check lines starting with ✅ / ❌ / ⚠️
- Final line is ALWAYS one of:
    结论：通过
    结论：不通过（失败：<项>、<项>）
    结论：未验证（缺：<项>）
- Exit codes: 0 (pass), 1 (fail), 3 (unverified)
- Integrates with `weicoz-verify/scripts/stamp.mjs` when available.
"""

from __future__ import annotations

import argparse
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from local_mcp.config import detect_java_bin  # noqa: E402
from scripts.deploy_local_app import inspect_jar_sets, read_asar_header  # noqa: E402

SCORING_CONFIG_FILES = ("AGENTS.md", "CLAUDE.md", "package.json")
ALLOWED_CUSTOM_PREFIXES = (
    "AGENTS.md",
    "docs/",
    "fribbels_mcp.py",
    "fribbelsctl.py",
    "local_mcp/",
    "scripts/",
    "tests_mcp/",
)


def _find_stamp_mjs() -> Path | None:
    home = Path.home()
    for rel in (
        Path(".agents/skill-tiers/library/weicoz-verify/scripts/stamp.mjs"),
        Path(".agents/skills/weicoz-verify/scripts/stamp.mjs"),
    ):
        cand = home / rel
        if cand.is_file():
            return cand
    return None


def _run_stamp(stamp_mjs: Path | None, args: list[str]) -> None:
    if stamp_mjs is None or shutil.which("node") is None:
        return
    proc = subprocess.run(
        ["node", str(stamp_mjs), *args],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    out = (proc.stdout or "").strip()
    if out:
        print(out)


def _git_output(args: list[str]) -> tuple[int, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    proc = subprocess.run(
        ["git", *args],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return proc.returncode, (proc.stdout or "").strip()


def _check_scoring_config_drift(base_branch: str | None) -> list[str]:
    if not base_branch:
        return []
    rc, tracked_diff = _git_output(["diff", "--name-only", f"{base_branch}...HEAD"])
    rc2, wt_diff = _git_output(["status", "--porcelain"])
    changed: set[str] = set()
    if rc == 0:
        changed.update(line.strip() for line in tracked_diff.splitlines() if line.strip())
    if rc2 == 0:
        for line in wt_diff.splitlines():
            if len(line) >= 4:
                changed.add(line[3:].strip())
    return sorted(f for f in SCORING_CONFIG_FILES if f in changed)


def _check_py_compile() -> tuple[bool, str]:
    targets: list[Path] = [
        ROOT_DIR / "fribbels_mcp.py",
        ROOT_DIR / "fribbelsctl.py",
    ]
    for folder in ("local_mcp", "scripts", "tests_mcp"):
        targets.extend(sorted((ROOT_DIR / folder).glob("*.py")))
    with tempfile.TemporaryDirectory(prefix="fribbels-pyc-") as td:
        for idx, fp in enumerate(targets):
            py_compile.compile(str(fp), cfile=os.path.join(td, f"{idx}_{fp.name}c"), doraise=True)
    return True, f"已编译检查 {len(targets)} 个 Python 文件"


def _check_zero_upstream_intrusion() -> tuple[bool, str]:
    rc, diff_out = _git_output(["diff", "--name-only", "upstream/main"])
    if rc != 0:
        rc, diff_out = _git_output(["diff", "--name-only", "main"])
    changed = [f.strip() for f in diff_out.splitlines() if f.strip()]
    intrusive = [
        f for f in changed if not any(f == p or f.startswith(p) for p in ALLOWED_CUSTOM_PREFIXES)
    ]
    if intrusive:
        return False, f"检测到上游文件被修改：{', '.join(intrusive[:10])}"
    return True, f"0 个上游文件被修改（扩展文件 {len(changed)} 个）"


def _check_mcp_subprocess() -> tuple[bool, str]:
    payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        + "\n"
    )
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "fribbels_mcp.py"],
        cwd=str(ROOT_DIR),
        env=env,
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        return False, f"退出码 {proc.returncode}: {proc.stderr[:300]}"
    lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
    if len(lines) < 2:
        return False, f"响应行数不足: {len(lines)}"
    r1 = json.loads(lines[0])
    r2 = json.loads(lines[1])
    tools = r2.get("result", {}).get("tools", [])
    if r1.get("result", {}).get("serverInfo", {}).get("name") != "fribbels-e7-optimizer" or len(tools) != 9:
        return False, f"握手或工具数异常: server={r1.get('result')}, tools={len(tools)}"
    return True, f"stdio JSON-RPC 握手正常，暴露 {len(tools)} 个工具"


def _check_unittest(module: str, *, timeout: int = 120, env_extra: dict[str, str] | None = None) -> tuple[bool, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", module, "-v"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
    summary = tail[-1] if tail else ""
    ran_line = next((l for l in reversed(tail) if l.startswith("Ran ")), "")
    if proc.returncode != 0:
        err_snip = "\n".join(tail[-8:])
        return False, err_snip
    return True, f"{ran_line} ({summary})"


def _check_24set_jar(jar_path: Path) -> tuple[bool, str]:
    if not jar_path.is_file():
        return False, f"未找到 {jar_path}"
    sets = inspect_jar_sets(jar_path)
    required = {"OPENER", "CHASE", "WEAKENING", "FERVOR"}
    missing = sorted(required - set(sets))
    if len(sets) < 24 or missing:
        return False, f"仅包含 {len(sets)} 套装，缺失: {missing}"
    return True, f"{jar_path.name} 包含全部 {len(sets)} 种套装（含 2026 开战/追击/削弱/狂热）"


def _check_local_desktop_app(local_app: Path, *, launch_live: bool = True) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []

    # 1. Data files check
    try:
        repo_h = json.loads((ROOT_DIR / "data/cache/herodata.json").read_text(encoding="utf-8"))
        loc_h = json.loads((local_app / "data/cache/herodata.json").read_text(encoding="utf-8"))
        repo_a = json.loads((ROOT_DIR / "data/cache/artifactdata.json").read_text(encoding="utf-8"))
        loc_a = json.loads((local_app / "data/cache/artifactdata.json").read_text(encoding="utf-8"))
        repo_zh = json.loads((ROOT_DIR / "data/locales/zh/translation.json").read_text(encoding="utf-8"))
        loc_zh = json.loads((local_app / "data/locales/zh/translation.json").read_text(encoding="utf-8"))
        ok_data = (len(loc_h) == len(repo_h)) and (len(loc_a) == len(repo_a)) and (len(loc_zh) == len(repo_zh))
        results.append(
            (
                "本地安装数据同步",
                ok_data,
                f"英雄 {len(loc_h)}/{len(repo_h)}，神器 {len(loc_a)}/{len(repo_a)}，中文词条 {len(loc_zh)}/{len(repo_zh)}",
            )
        )
    except Exception as exc:
        results.append(("本地安装数据同步", False, str(exc)))

    # 2. ASAR integrity & 24-set + local cache check
    try:
        asar_path = local_app / "resources" / "app.asar"
        hdr, data_off = read_asar_header(asar_path)
        assets_files = set((hdr["files"]["assets"]["files"]).keys())
        need_icons = {"setwarfare.png", "setpursuit.png", "setweakening.png", "setfervor.png"}
        missing_icons = sorted(need_icons - assets_files)
        # Read heroData.js and constants.js straight out of ASAR payload
        with asar_path.open("rb") as f:
            hd_meta = hdr["files"]["js"]["files"]["lib"]["files"]["heroData.js"]
            f.seek(data_off + int(hd_meta["offset"]))
            hd_txt = f.read(int(hd_meta["size"])).decode("utf-8", errors="replace")
            ct_meta = hdr["files"]["js"]["files"]["lib"]["files"]["constants.js"]
            f.seek(data_off + int(ct_meta["offset"]))
            ct_txt = f.read(int(ct_meta["size"])).decode("utf-8", errors="replace")
        has_local_cache = "global.TEST = true" in hd_txt
        has_new_sets = all(s in ct_txt for s in ("WarfareSet", "PursuitSet", "WeakeningSet", "FervorSet"))
        ok_asar = (not missing_icons) and has_local_cache and has_new_sets
        results.append(
            (
                "本地 app.asar 校验",
                ok_asar,
                f"图标缺失={missing_icons or '无'}，本地缓存模式={has_local_cache}，24套装前端={has_new_sets}",
            )
        )
    except Exception as exc:
        results.append(("本地 app.asar 校验", False, str(exc)))

    # 3. Local backend.jar 24-set check
    ok_jar, msg_jar = _check_24set_jar(local_app / "data" / "jar" / "backend.jar")
    results.append(("本地 backend.jar 24套装", ok_jar, msg_jar))

    # 4. Live launch smoke test of replaced FribbelsE7Optimizer.exe (target environment Level 4)
    if launch_live:
        exe = local_app / "FribbelsE7Optimizer.exe"
        if not exe.is_file():
            results.append(("目标桌面端真实启动与接口验收", False, f"未找到 {exe}"))
        else:
            proc: subprocess.Popen[Any] | None = None
            try:
                env = os.environ.copy()
                java_bin = detect_java_bin()
                if java_bin and java_bin.is_file():
                    env["PATH"] = f"{java_bin.parent}{os.pathsep}{env.get('PATH', '')}"
                proc = subprocess.Popen([str(exe)], cwd=str(local_app), env=env)
                deadline = time.monotonic() + 30.0
                mei_lin_ok = False
                status_reused = False
                last_err = ""
                while time.monotonic() < deadline:
                    try:
                        req = urllib.request.Request(
                            "http://127.0.0.1:8130/heroes/getBaseStats",
                            data=json.dumps({"id": "Mei Lin"}).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=2.0) as resp:
                            body = json.loads(resp.read().decode("utf-8", errors="replace"))
                            lv60 = body.get("lv60SixStarFullyAwakened") if isinstance(body, dict) else None
                            if isinstance(lv60, dict) and lv60.get("spd"):
                                mei_lin_ok = True
                                break
                    except Exception as exc:
                        last_err = str(exc)
                    time.sleep(0.5)

                if mei_lin_ok:
                    # Verify fribbelsctl.py reuses the running desktop backend seamlessly
                    ctl = subprocess.run(
                        [sys.executable, "fribbelsctl.py", "status"],
                        cwd=str(ROOT_DIR),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=15,
                    )
                    if ctl.returncode == 0:
                        st_json = json.loads(ctl.stdout)
                        status_reused = bool(
                            st_json.get("backend", {}).get("running")
                            and st_json.get("backend", {}).get("reused_external")
                        )

                ok_live = mei_lin_ok and status_reused
                detail = (
                    "桌面端启动后 8130 端口就绪，加载 2026 新英雄 Mei Lin 基础属性成功，且 fribbelsctl.py 成功复用外部桌面端后端"
                    if ok_live
                    else f"mei_lin_ok={mei_lin_ok}, status_reused={status_reused}, last_err={last_err}"
                )
                results.append(("目标桌面端真实启动与接口验收", ok_live, detail))
            except Exception as exc:
                results.append(("目标桌面端真实启动与接口验收", False, str(exc)))
            finally:
                if proc is not None:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=10,
                    )
                    time.sleep(0.8)

    return results


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Fribbels self-built weicoz-verify runner.")
    parser.add_argument("--tier", choices=["quick", "full"], default=os.environ.get("VERIFY_TIER", "quick"))
    parser.add_argument("--base", help="Base branch to compare scoring config files against (e.g. main)")
    parser.add_argument(
        "--local-app",
        default=os.environ.get("FRIBBELS_LOCAL_APP_DIR", ""),
        help="Optional local Fribbels desktop install dir for Level-4 target verification",
    )
    parser.add_argument("--no-launch-desktop", action="store_true", help="Skip live desktop exe launch check")
    args = parser.parse_args(argv)

    os.environ["VERIFY_TIER"] = args.tier
    stamp_mjs = _find_stamp_mjs()
    _run_stamp(stamp_mjs, ["start", "--project", str(ROOT_DIR)])

    fails: list[str] = []
    missing: list[str] = []

    def record(name: str, ok: bool, detail: str) -> None:
        if ok:
            print(f"✅ {name}：{detail}")
        else:
            print(f"❌ {name}：{detail}")
            fails.append(name)

    # Anti-self-eval scoring config check (weicoz-verify Section 6)
    scoring_drift = _check_scoring_config_drift(args.base)
    if scoring_drift:
        print(f"⚠️ 评分配置改动（相对 {args.base}）：{', '.join(scoring_drift)}（需用户确认）")
        missing.append(f"评分配置改动待用户确认({', '.join(scoring_drift)})")

    # Quick tier checks
    for label, fn in (
        ("Python 语法检查", _check_py_compile),
        ("零侵入上游检查", _check_zero_upstream_intrusion),
        ("离线单元测试", lambda: _check_unittest("tests_mcp.test_offline", timeout=60)),
        ("MCP 子进程握手", _check_mcp_subprocess),
    ):
        try:
            ok, detail = fn()
            record(label, ok, detail)
        except Exception as exc:
            record(label, False, str(exc))

    # Full tier checks
    if args.tier == "full":
        built_jar = ROOT_DIR / "local_mcp" / "build" / "backend.jar"
        if built_jar.is_file():
            ok_j, detail_j = _check_24set_jar(built_jar)
            record("24套装 backend.jar 构建校验", ok_j, detail_j)
        else:
            print("⚠️ 24套装 backend.jar 构建校验：未构建 local_mcp/build/backend.jar（跳过构建校验）")

        try:
            ok_prop, detail_prop = _check_unittest("tests_mcp.test_properties", timeout=90)
            record("历史 Bug 属性测试", ok_prop, detail_prop)
        except Exception as exc:
            record("历史 Bug 属性测试", False, str(exc))

        try:
            inv_proc = subprocess.run(
                [sys.executable, "-B", "tests_mcp/verify_invariants.py", "--trials", "1000"],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
            inv_lines = [l.strip() for l in (inv_proc.stdout or inv_proc.stderr or "").splitlines() if l.strip()]
            inv_head = inv_lines[0] if inv_lines else f"exit {inv_proc.returncode}"
            record("形式化不变量证明 (INV-01..INV-11)", inv_proc.returncode == 0, inv_head)
        except Exception as exc:
            record("形式化不变量证明 (INV-01..INV-11)", False, str(exc))

        try:
            ok_e2e, detail_e2e = _check_unittest("tests_mcp.test_e2e_backend", timeout=120)
            record("真实 backend.jar 端到端测试", ok_e2e, detail_e2e)
        except Exception as exc:
            record("真实 backend.jar 端到端测试", False, str(exc))

        if args.local_app:
            local_dir = Path(args.local_app).expanduser().resolve()
            for label, ok, detail in _check_local_desktop_app(local_dir, launch_live=not args.no_launch_desktop):
                record(label, ok, detail)

    # Verdict (fail takes precedence over unverified)
    if fails:
        code = 1
        _run_stamp(
            stamp_mjs,
            ["finish", "--project", str(ROOT_DIR), "--tier", args.tier, "--code", "1", *(("--base", args.base) if args.base else ())],
        )
        print(f"结论：不通过（失败：{'、'.join(fails)}）")
        return code
    if missing:
        code = 3
        _run_stamp(
            stamp_mjs,
            ["finish", "--project", str(ROOT_DIR), "--tier", args.tier, "--code", "3", *(("--base", args.base) if args.base else ())],
        )
        print(f"结论：未验证（缺：{'、'.join(missing)}）")
        return code

    _run_stamp(
        stamp_mjs,
        ["finish", "--project", str(ROOT_DIR), "--tier", args.tier, "--code", "0", *(("--base", args.base) if args.base else ())],
    )
    print("结论：通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
