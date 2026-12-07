"""Environment-driven configuration & runtime auto-discovery for Fribbels local MCP.

All paths prefer environment variables and fall back to portable auto-discovery
without hardcoding user-specific or sensitive paths.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_BACKEND_URL = "http://127.0.0.1:8130"


def _windows_documents_dir() -> Path | None:
    if platform.system() != "Windows":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw, _ = winreg.QueryValueEx(key, "Personal")
            expanded = os.path.expandvars(str(raw))
            if expanded:
                return Path(expanded)
    except Exception:
        pass
    return None


def detect_saves_dir() -> Path:
    env_dir = os.environ.get("FRIBBELS_SAVES_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()

    docs_candidates: list[Path] = []
    win_docs = _windows_documents_dir()
    if win_docs is not None:
        docs_candidates.append(win_docs / "FribbelsOptimizerSaves")
    docs_candidates.append(Path.home() / "Documents" / "FribbelsOptimizerSaves")

    for candidate in docs_candidates:
        if candidate.is_dir():
            return candidate
    return docs_candidates[0]


def detect_backend_jar(repo_dir: Path = ROOT_DIR) -> Path | None:
    env_jar = os.environ.get("FRIBBELS_BACKEND_JAR", "").strip()
    if env_jar:
        p = Path(env_jar).expanduser()
        return p if p.is_file() else p

    env_install = os.environ.get("FRIBBELS_INSTALL_DIR", "").strip()
    candidates: list[Path] = [
        repo_dir / "data" / "jar" / "backend.jar",
        repo_dir / "backend" / "target" / "backend.jar",
    ]
    if env_install:
        candidates.append(Path(env_install).expanduser() / "data" / "jar" / "backend.jar")

    if platform.system() == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "FribbelsE7Optimizer" / "data" / "jar" / "backend.jar")
        prog_files = os.environ.get("ProgramFiles", "")
        if prog_files:
            candidates.append(Path(prog_files) / "FribbelsE7Optimizer" / "data" / "jar" / "backend.jar")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_java8_path(path: Path) -> bool:
    text = str(path).lower()
    return any(tok in text for tok in ("1.8", "jdk8", "jre8", "jdk-8", "jre-8", "corretto-1.8", "temurin-8"))


def detect_java_bin() -> Path | None:
    env_java = os.environ.get("FRIBBELS_JAVA_BIN", "").strip()
    if env_java:
        p = Path(env_java).expanduser()
        return p if p.is_file() else p

    exe_name = "java.exe" if platform.system() == "Windows" else "java"

    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        candidate = Path(java_home).expanduser() / "bin" / exe_name
        if candidate.is_file():
            return candidate

    on_path = shutil.which("java")
    if on_path:
        return Path(on_path)

    search_roots: list[Path] = [Path.home() / ".jdks"]
    if platform.system() == "Windows":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_key, "")
            if not base:
                continue
            bp = Path(base)
            for sub in ("Java", "Amazon Corretto", "Eclipse Adoptium", "Zulu", "Microsoft", "AdoptOpenJDK"):
                search_roots.append(bp / sub)
    elif platform.system() == "Darwin":
        search_roots.append(Path("/Library/Java/JavaVirtualMachines"))
    else:
        search_roots.append(Path("/usr/lib/jvm"))

    found: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                for rel in (Path("bin") / exe_name, Path("jre") / "bin" / exe_name, Path("Contents/Home/bin") / exe_name):
                    cand = child / rel
                    if cand.is_file():
                        found.append(cand)
        except OSError:
            continue

    if not found:
        return None

    # Prefer Java 8 (Fribbels backend.jar targets Java 8 64-bit)
    found.sort(key=lambda p: (0 if _is_java8_path(p) else 1, "jre" in str(p).lower(), str(p)))
    return found[0]


def probe_java_version(java_bin: Path | None) -> dict[str, object]:
    if java_bin is None or not java_bin.is_file():
        return {"available": False, "path": str(java_bin) if java_bin else None, "version": None, "is_64bit": None}
    try:
        proc = subprocess.run(
            [str(java_bin), "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        raw = (proc.stderr or proc.stdout or "").strip()
        first_line = raw.splitlines()[0] if raw else ""
        is_64 = "64-bit" in raw.lower()
        return {
            "available": proc.returncode == 0,
            "path": str(java_bin),
            "version": first_line,
            "is_64bit": is_64,
        }
    except Exception as exc:
        return {"available": False, "path": str(java_bin), "version": None, "is_64bit": None, "error": str(exc)}


@dataclass
class RuntimeConfig:
    repo_dir: Path
    backend_url: str
    backend_jar: Path | None
    java_bin: Path | None
    saves_dir: Path
    max_ram_gb: int = 4
    enable_gpu: bool = False
    http_timeout: float = 120.0

    @classmethod
    def from_env(cls, *, repo_dir: Path | None = None, backend_url: str | None = None, saves_dir: Path | None = None) -> "RuntimeConfig":
        resolved_repo = Path(repo_dir) if repo_dir else Path(os.environ.get("FRIBBELS_REPO_DIR", str(ROOT_DIR))).expanduser()
        url = (backend_url or os.environ.get("FRIBBELS_BACKEND_URL", DEFAULT_BACKEND_URL)).rstrip("/")
        sdir = Path(saves_dir).expanduser() if saves_dir else detect_saves_dir()
        max_ram_raw = os.environ.get("FRIBBELS_MAX_RAM_GB", "4").strip()
        try:
            max_ram = max(1, min(int(max_ram_raw), 32))
        except ValueError:
            max_ram = 4
        gpu_raw = os.environ.get("FRIBBELS_GPU", "0").strip().lower()
        enable_gpu = gpu_raw in ("1", "true", "yes", "on")
        return cls(
            repo_dir=resolved_repo,
            backend_url=url,
            backend_jar=detect_backend_jar(resolved_repo),
            java_bin=detect_java_bin(),
            saves_dir=sdir,
            max_ram_gb=max_ram,
            enable_gpu=enable_gpu,
        )

    @property
    def data_dir(self) -> Path:
        return self.repo_dir / "data"

    @property
    def default_autosave_path(self) -> Path:
        return self.saves_dir / "autosave.json"
