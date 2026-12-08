"""Build updated 24-set `backend.jar` and safely upgrade/rollback local Fribbels Desktop App.

Zero-dependency (Python 3.10+ stdlib only):
- `build-jar`: compiles `backend/src/main/java` (all 24 sets + GPU fixes) using Java 8 javac + Lombok
  and repacks a fat JAR based on `data/jar/backend.jar` into `local_mcp/build/backend.jar` (gitignored).
- `deploy`: backs up target Fribbels install dir (timestamped immutable backup), updates `data/jar/backend.jar`,
  patches `resources/app.asar` (streaming untouched `node_modules`/`main.prod.js` byte-for-byte while
  overlaying latest `app/` HTML/JS/CSS/assets including 24-set UI & `global.TEST = true`), and syncs
  `data/cache`, `data/locales`, `data/cachedimages` (preserving `data/py` and never touching user saves).
- `rollback`: restores a target install dir from a previous backup directory.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from local_mcp.config import detect_java_bin  # noqa: E402

DEFAULT_BUILT_JAR = ROOT_DIR / "local_mcp" / "build" / "backend.jar"
ASAR_OVERLAY_DIRS = ("assets", "css", "js")
ASAR_OVERLAY_FILES = ("app.html",)
SYNC_DATA_SUBDIRS = ("cache", "locales", "cachedimages")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_lombok_jar() -> Path | None:
    env_jar = os.environ.get("FRIBBELS_LOMBOK_JAR", "").strip()
    if env_jar:
        p = Path(env_jar).expanduser()
        return p if p.is_file() else None

    m2_lombok = Path.home() / ".m2" / "repository" / "org" / "projectlombok" / "lombok"
    if not m2_lombok.is_dir():
        return None
    jars = sorted(m2_lombok.rglob("lombok-*.jar"), key=lambda p: p.name)
    # Prefer 1.18.4..1.18.24 (Java 8 + @Wither compatible)
    for pref in ("1.18.4", "1.18.16", "1.18.22", "1.18.24"):
        for j in jars:
            if pref in j.name and "sources" not in j.name and "javadoc" not in j.name:
                return j
    for j in jars:
        if "sources" not in j.name and "javadoc" not in j.name:
            return j
    return None


def inspect_jar_sets(jar_path: Path) -> list[str]:
    java_bin = detect_java_bin()
    if java_bin is None:
        return []
    javap_name = "javap.exe" if platform.system() == "Windows" else "javap"
    javap = java_bin.parent / javap_name
    if not javap.is_file():
        return []
    proc = subprocess.run(
        [str(javap), "-cp", str(jar_path), "com.fribbels.enums.Set"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        return []
    sets: list[str] = []
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s.startswith("public static final com.fribbels.enums.Set "):
            name = s.rsplit(" ", 1)[-1].rstrip(";")
            sets.append(name)
    return sets


def build_backend_jar(
    *,
    output_jar: Path = DEFAULT_BUILT_JAR,
    base_jar: Path | None = None,
) -> dict[str, Any]:
    """Compile `backend/src/main/java` with Java 8 + Lombok and repack fat JAR."""
    java_bin = detect_java_bin()
    if java_bin is None or not java_bin.is_file():
        raise RuntimeError("Java 8 JDK not found. Set FRIBBELS_JAVA_BIN or JAVA_HOME.")
    javac_name = "javac.exe" if platform.system() == "Windows" else "javac"
    javac = java_bin.parent / javac_name
    if not javac.is_file():
        raise RuntimeError(f"javac not found next to java ({javac}). A JDK (not JRE) is required.")

    lombok_jar = detect_lombok_jar()
    if lombok_jar is None or not lombok_jar.is_file():
        raise RuntimeError("lombok jar not found in ~/.m2. Set FRIBBELS_LOMBOK_JAR.")

    src_jar = base_jar or (ROOT_DIR / "data" / "jar" / "backend.jar")
    if not src_jar.is_file():
        raise FileNotFoundError(f"Base backend.jar not found: {src_jar}")

    src_root = ROOT_DIR / "backend" / "src" / "main" / "java"
    java_files = sorted(str(p) for p in src_root.rglob("*.java"))
    if not java_files:
        raise RuntimeError(f"No .java files found under {src_root}")

    cp_sep = ";" if platform.system() == "Windows" else ":"
    with tempfile.TemporaryDirectory(prefix="fribbels-jar-build-") as td:
        classes_dir = Path(td) / "classes"
        classes_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(javac),
            "-encoding",
            "UTF-8",
            "-source",
            "1.8",
            "-target",
            "1.8",
            "-cp",
            f"{lombok_jar}{cp_sep}{src_jar}",
            "-d",
            str(classes_dir),
            *java_files,
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace")[-1500:]
            raise RuntimeError(f"javac failed (exit {proc.returncode}):\n{err}")

        compiled_classes = sorted(classes_dir.rglob("*.class"))
        if not compiled_classes:
            raise RuntimeError("javac succeeded but produced 0 .class files.")

        output_jar.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".backend.", suffix=".jar.tmp", dir=str(output_jar.parent))
        os.close(fd)
        tmp_jar = Path(tmp_name)
        try:
            with zipfile.ZipFile(src_jar, "r") as zin, zipfile.ZipFile(
                tmp_jar, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
            ) as zout:
                # Copy all third-party libraries & resources, replacing old com/fribbels/*.class
                for info in zin.infolist():
                    if info.filename.startswith("com/fribbels/") and info.filename.endswith(".class"):
                        continue
                    data = zin.read(info.filename)
                    zout.writestr(info, data)

                # Write freshly compiled com/fribbels/**/*.class
                for cls_file in compiled_classes:
                    arcname = cls_file.relative_to(classes_dir).as_posix()
                    zout.write(cls_file, arcname)

            os.replace(str(tmp_jar), str(output_jar))
        except Exception:
            tmp_jar.unlink(missing_ok=True)
            raise

    sets_in_jar = inspect_jar_sets(output_jar)
    return {
        "ok": True,
        "output_jar": str(output_jar.resolve()),
        "size_bytes": output_jar.stat().st_size,
        "sha256": _sha256(output_jar),
        "java_sources": len(java_files),
        "compiled_classes": len(compiled_classes),
        "sets_count": len(sets_in_jar),
        "sets": sets_in_jar,
    }


# ---------------------------------------------------------------------------
# Pure-Python Electron ASAR streaming patcher
# ---------------------------------------------------------------------------
def read_asar_header(asar_path: Path) -> tuple[dict[str, Any], int]:
    """Return (header_dict, data_start_offset)."""
    with asar_path.open("rb") as f:
        h0, h1, _h2, slen = struct.unpack("<IIII", f.read(16))
        if h0 != 4:
            raise ValueError(f"Invalid ASAR magic header size {h0} in {asar_path}")
        hdr = json.loads(f.read(slen).decode("utf-8"))
        data_offset = 8 + h1
    return hdr, data_offset


def _collect_asar_files(node: dict[str, Any], prefix: str = "") -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, val in (node.get("files") or {}).items():
        rel = f"{prefix}/{name}" if prefix else name
        if "files" in val:
            out.update(_collect_asar_files(val, rel))
        else:
            out[rel] = dict(val)
    return out


def _insert_tree(root: dict[str, Any], rel_path: str, leaf: dict[str, Any]) -> None:
    parts = rel_path.split("/")
    cur = root
    for part in parts[:-1]:
        files_map = cur.setdefault("files", {})
        cur = files_map.setdefault(part, {"files": {}})
    cur.setdefault("files", {})[parts[-1]] = leaf


def patch_asar(
    asar_path: Path,
    overlays: dict[str, Path],
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Stream-patch an Electron ASAR archive with replacement/new files (atomic swap)."""
    hdr, orig_data_offset = read_asar_header(asar_path)
    existing_files = _collect_asar_files(hdr)

    # Normalized overlay keys using forward slashes
    norm_overlays = {k.replace("\\", "/").lstrip("/"): v for k, v in overlays.items()}
    all_keys = sorted(set(existing_files.keys()) | set(norm_overlays.keys()))

    new_header: dict[str, Any] = {"files": {}}
    write_plan: list[tuple[str, str, Any]] = []  # (key, 'overlay'|'orig', Path|(offset, size))
    cur_offset = 0
    replaced_count = 0
    added_count = 0

    for key in all_keys:
        if key in norm_overlays:
            src = norm_overlays[key]
            size = src.stat().st_size
            leaf = {"size": size, "offset": str(cur_offset)}
            _insert_tree(new_header, key, leaf)
            write_plan.append((key, "overlay", src))
            cur_offset += size
            if key in existing_files:
                replaced_count += 1
            else:
                added_count += 1
        else:
            meta = existing_files[key]
            if meta.get("unpacked"):
                _insert_tree(new_header, key, dict(meta))
                continue
            size = int(meta["size"])
            orig_off = int(meta["offset"])
            leaf = dict(meta)
            leaf["offset"] = str(cur_offset)
            _insert_tree(new_header, key, leaf)
            write_plan.append((key, "orig", (orig_off, size)))
            cur_offset += size

    header_bytes = json.dumps(new_header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(header_bytes) % 4)) % 4
    padded_header = header_bytes + (b"\x00" * pad)
    header_string_len = len(header_bytes)
    header_pickle_payload = 4 + len(padded_header)
    header_pickle_size = 4 + header_pickle_payload
    prefix_bytes = struct.pack("<IIII", 4, header_pickle_size, header_pickle_payload, header_string_len)

    dest = output_path or asar_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".app.", suffix=".asar.tmp", dir=str(dest.parent))
    os.close(fd)
    tmp_asar = Path(tmp_name)

    try:
        with asar_path.open("rb") as fin, tmp_asar.open("wb") as fout:
            fout.write(prefix_bytes)
            fout.write(padded_header)
            for _key, mode, payload in write_plan:
                if mode == "overlay":
                    with Path(payload).open("rb") as fsrc:
                        shutil.copyfileobj(fsrc, fout, length=262144)
                else:
                    orig_off, size = payload
                    fin.seek(orig_data_offset + orig_off)
                    remaining = size
                    while remaining > 0:
                        chunk = fin.read(min(remaining, 262144))
                        if not chunk:
                            raise IOError("Unexpected EOF reading original ASAR payload")
                        fout.write(chunk)
                        remaining -= len(chunk)

        # Self-verify repacked ASAR header & total length before atomic swap
        ver_hdr, ver_data_off = read_asar_header(tmp_asar)
        expected_total = ver_data_off + cur_offset
        actual_total = tmp_asar.stat().st_size
        if actual_total != expected_total:
            raise RuntimeError(f"Repacked ASAR size mismatch: {actual_total} != {expected_total}")
        if len(_collect_asar_files(ver_hdr)) != len(all_keys):
            raise RuntimeError("Repacked ASAR file count mismatch.")

        os.replace(str(tmp_asar), str(dest))
    except Exception:
        tmp_asar.unlink(missing_ok=True)
        raise

    return {
        "asar_path": str(dest.resolve()),
        "total_files": len(all_keys),
        "replaced_files": replaced_count,
        "added_files": added_count,
        "size_bytes": dest.stat().st_size,
    }


def _is_fribbels_running() -> bool:
    if platform.system() != "Windows":
        return False
    proc = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq FribbelsE7Optimizer.exe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    return "FribbelsE7Optimizer.exe" in (proc.stdout or "")


def deploy_local_app(
    *,
    target_dir: Path,
    skip_jar: bool = False,
    backup_root: Path | None = None,
) -> dict[str, Any]:
    target = target_dir.expanduser().resolve()
    exe_path = target / "FribbelsE7Optimizer.exe"
    asar_path = target / "resources" / "app.asar"
    if not exe_path.is_file() or not asar_path.is_file():
        raise FileNotFoundError(
            f"Target does not look like a Fribbels Desktop install (missing FribbelsE7Optimizer.exe or resources/app.asar): {target}"
        )
    if _is_fribbels_running():
        raise RuntimeError("FribbelsE7Optimizer.exe is currently running. Close it before deploying.")

    # 1. Build latest 24-set backend.jar first (before touching target)
    jar_info = None
    if not skip_jar:
        jar_info = build_backend_jar(output_jar=DEFAULT_BUILT_JAR)

    # 2. Immutable timestamped backup of replaced components
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    b_parent = backup_root.expanduser().resolve() if backup_root else target.parent
    backup_dir = b_parent / f"{target.name}-backup-{stamp}"
    counter = 1
    while backup_dir.exists():
        backup_dir = b_parent / f"{target.name}-backup-{stamp}-{counter}"
        counter += 1
    backup_dir.mkdir(parents=True, exist_ok=False)

    manifest: dict[str, Any] = {
        "timestamp": stamp,
        "target_dir": str(target),
        "repo_dir": str(ROOT_DIR),
        "backed_up": {},
    }
    # Backup app.asar
    (backup_dir / "resources").mkdir(parents=True, exist_ok=True)
    shutil.copy2(asar_path, backup_dir / "resources" / "app.asar")
    manifest["backed_up"]["resources/app.asar"] = _sha256(asar_path)

    # Backup backend.jar
    target_jar = target / "data" / "jar" / "backend.jar"
    if target_jar.is_file():
        (backup_dir / "data" / "jar").mkdir(parents=True, exist_ok=True)
        shutil.copy2(target_jar, backup_dir / "data" / "jar" / "backend.jar")
        manifest["backed_up"]["data/jar/backend.jar"] = _sha256(target_jar)

    # Backup data/cache and data/locales (lightweight, exact restore)
    for sub in ("cache", "locales"):
        src_sub = target / "data" / sub
        if src_sub.is_dir():
            shutil.copytree(src_sub, backup_dir / "data" / sub)
            manifest["backed_up"][f"data/{sub}"] = True

    (backup_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3. Deploy new 24-set backend.jar
    if jar_info is not None:
        target_jar.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(jar_info["output_jar"]), target_jar)

    # 4. Patch resources/app.asar with latest repo app/ assets, css, js, app.html
    overlays: dict[str, Path] = {}
    repo_app = ROOT_DIR / "app"
    for fname in ASAR_OVERLAY_FILES:
        fp = repo_app / fname
        if fp.is_file():
            overlays[fname] = fp
    for dname in ASAR_OVERLAY_DIRS:
        dp = repo_app / dname
        if dp.is_dir():
            for fp in dp.rglob("*"):
                if fp.is_file():
                    rel = fp.relative_to(repo_app).as_posix()
                    overlays[rel] = fp
    asar_info = patch_asar(asar_path, overlays)

    # 5. Sync data/cache, data/locales, data/cachedimages (preserving data/py untouched!)
    synced_counts: dict[str, int] = {}
    for sub in SYNC_DATA_SUBDIRS:
        src_dir = ROOT_DIR / "data" / sub
        dst_dir = target / "data" / sub
        if not src_dir.is_dir():
            continue
        dst_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for fp in src_dir.rglob("*"):
            if not fp.is_file():
                continue
            rel = fp.relative_to(src_dir)
            out_fp = dst_dir / rel
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            if not out_fp.is_file() or out_fp.stat().st_size != fp.stat().st_size or _sha256(out_fp) != _sha256(fp):
                shutil.copy2(fp, out_fp)
                copied += 1
        synced_counts[f"data/{sub}"] = copied

    return {
        "ok": True,
        "target_dir": str(target),
        "backup_dir": str(backup_dir),
        "jar_build": jar_info,
        "asar_patch": asar_info,
        "synced_data_files": synced_counts,
        "preserved_data_py": (target / "data" / "py").is_dir(),
    }


def rollback_local_app(*, target_dir: Path, backup_dir: Path) -> dict[str, Any]:
    target = target_dir.expanduser().resolve()
    backup = backup_dir.expanduser().resolve()
    if not backup.is_dir():
        raise FileNotFoundError(f"Backup dir not found: {backup}")
    if _is_fribbels_running():
        raise RuntimeError("FribbelsE7Optimizer.exe is currently running. Close it before rolling back.")

    restored: list[str] = []
    b_asar = backup / "resources" / "app.asar"
    if b_asar.is_file():
        shutil.copy2(b_asar, target / "resources" / "app.asar")
        restored.append("resources/app.asar")
    b_jar = backup / "data" / "jar" / "backend.jar"
    if b_jar.is_file():
        shutil.copy2(b_jar, target / "data" / "jar" / "backend.jar")
        restored.append("data/jar/backend.jar")
    for sub in ("cache", "locales"):
        b_sub = backup / "data" / sub
        if b_sub.is_dir():
            dst_sub = target / "data" / sub
            if dst_sub.is_dir():
                shutil.rmtree(dst_sub)
            shutil.copytree(b_sub, dst_sub)
            restored.append(f"data/{sub}")
    return {"ok": True, "target_dir": str(target), "backup_dir": str(backup), "restored": restored}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Build 24-set backend.jar & upgrade/rollback local Fribbels Desktop App.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_jar = sub.add_parser("build-jar", help="Compile latest 24-set backend.jar into local_mcp/build/backend.jar")
    p_jar.add_argument("--output", default=str(DEFAULT_BUILT_JAR), help="Output fat JAR path")

    p_dep = sub.add_parser("deploy", help="Backup & upgrade a local Fribbels Desktop installation")
    p_dep.add_argument("--target", required=True, help="Local FribbelsE7Optimizer install directory")
    p_dep.add_argument("--skip-jar", action="store_true", help="Skip compiling/updating backend.jar")
    p_dep.add_argument("--backup-root", help="Optional parent directory for timestamped backup")

    p_rb = sub.add_parser("rollback", help="Restore a local Fribbels install from a backup directory")
    p_rb.add_argument("--target", required=True)
    p_rb.add_argument("--backup", required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "build-jar":
            res = build_backend_jar(output_jar=Path(args.output).expanduser())
        elif args.cmd == "deploy":
            res = deploy_local_app(
                target_dir=Path(args.target),
                skip_jar=args.skip_jar,
                backup_root=Path(args.backup_root) if args.backup_root else None,
            )
        else:
            res = rollback_local_app(target_dir=Path(args.target), backup_dir=Path(args.backup))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
