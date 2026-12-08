"""Environment-driven configuration & runtime auto-discovery for Fribbels local MCP."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_BACKEND_URL = "http://127.0.0.1:8130"
_JAVA8_TOKENS = ("1.8", "jdk8", "jre8", "jdk-8", "jre-8", "corretto-1.8", "temurin-8")
_WIN_JVM_VENDORS = ("Java", "Amazon Corretto", "Eclipse Adoptium", "Zulu", "Microsoft", "AdoptOpenJDK")


def _windows_documents_dir() -> Path | None:
    if platform.system() != "Windows":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        ) as key:
            expanded = os.path.expandvars(str(winreg.QueryValueEx(key, "Personal")[0]))
            return Path(expanded) if expanded else None
    except Exception:
        return None


def detect_saves_dir() -> Path:
    if env_dir := os.environ.get("FRIBBELS_SAVES_DIR", "").strip():
        return Path(env_dir).expanduser()
    win_docs = _windows_documents_dir()
    cands = ([win_docs / "FribbelsOptimizerSaves"] if win_docs else []) + [
        Path.home() / "Documents/FribbelsOptimizerSaves"
    ]
    return next((c for c in cands if c.is_dir()), cands[0])


def detect_backend_jar(repo_dir: Path = ROOT_DIR) -> Path | None:
    if env_jar := os.environ.get("FRIBBELS_BACKEND_JAR", "").strip():
        return Path(env_jar).expanduser()
    cands = [repo_dir / "local_mcp/build/backend.jar"]
    if env_install := os.environ.get("FRIBBELS_INSTALL_DIR", "").strip():
        cands.append(Path(env_install).expanduser() / "data/jar/backend.jar")
    cands += [repo_dir / "data/jar/backend.jar", repo_dir / "backend/target/backend.jar"]
    if platform.system() == "Windows":
        cands += [
            Path(b) / sub / "data/jar/backend.jar"
            for k, sub in (("LOCALAPPDATA", "Programs/FribbelsE7Optimizer"), ("ProgramFiles", "FribbelsE7Optimizer"))
            if (b := os.environ.get(k, ""))
        ]
    return next((c for c in cands if c.is_file()), None)


def _is_java8_path(path: Path) -> bool:
    text = str(path).lower()
    return any(tok in text for tok in _JAVA8_TOKENS)


def detect_java_bin() -> Path | None:
    if env_java := os.environ.get("FRIBBELS_JAVA_BIN", "").strip():
        return Path(env_java).expanduser()
    sys_name = platform.system()
    exe = "java.exe" if sys_name == "Windows" else "java"
    if (jh := os.environ.get("JAVA_HOME", "").strip()) and (c := Path(jh).expanduser() / "bin" / exe).is_file():
        return c
    if on_path := shutil.which("java"):
        return Path(on_path)
    roots = [Path.home() / ".jdks"]
    if sys_name == "Windows":
        roots += [
            Path(b) / sub
            for k in ("ProgramFiles", "ProgramFiles(x86)")
            if (b := os.environ.get(k, ""))
            for sub in _WIN_JVM_VENDORS
        ]
    else:
        roots.append(Path("/Library/Java/JavaVirtualMachines" if sys_name == "Darwin" else "/usr/lib/jvm"))
    rels = (Path("bin") / exe, Path("jre/bin") / exe, Path("Contents/Home/bin") / exe)
    found: list[Path] = []
    for root in roots:
        if root.is_dir():
            try:
                found.extend(c for child in root.iterdir() for rel in rels if (c := child / rel).is_file())
            except OSError:
                pass
    if not found:
        return None
    found.sort(key=lambda p: (0 if _is_java8_path(p) else 1, "jre" in str(p).lower(), str(p)))
    return found[0]


def probe_java_version(java_bin: Path | None) -> dict[str, object]:
    if java_bin is None or not java_bin.is_file():
        return {"available": False, "path": str(java_bin) if java_bin else None, "version": None, "is_64bit": None}
    try:
        proc = subprocess.run(
            [str(java_bin), "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
        )
        raw = (proc.stderr or proc.stdout or "").strip()
        return {
            "available": proc.returncode == 0,
            "path": str(java_bin),
            "version": raw.splitlines()[0] if raw else "",
            "is_64bit": "64-bit" in raw.lower(),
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
    def from_env(
        cls, *, repo_dir: Path | None = None, backend_url: str | None = None, saves_dir: Path | None = None
    ) -> "RuntimeConfig":
        repo = Path(repo_dir) if repo_dir else Path(os.environ.get("FRIBBELS_REPO_DIR", str(ROOT_DIR))).expanduser()
        url = (backend_url or os.environ.get("FRIBBELS_BACKEND_URL", DEFAULT_BACKEND_URL)).rstrip("/")
        sdir = Path(saves_dir).expanduser() if saves_dir else detect_saves_dir()
        try:
            max_ram = max(1, min(int(os.environ.get("FRIBBELS_MAX_RAM_GB", "4").strip()), 32))
        except ValueError:
            max_ram = 4
        gpu = os.environ.get("FRIBBELS_GPU", "0").strip().lower() in ("1", "true", "yes", "on")
        return cls(repo, url, detect_backend_jar(repo), detect_java_bin(), sdir, max_ram, gpu)

    @property
    def data_dir(self) -> Path:
        return self.repo_dir / "data"

    @property
    def default_autosave_path(self) -> Path:
        return self.saves_dir / "autosave.json"
