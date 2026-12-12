"""Local-only setup. No service, account, documents or optional imports needed by the CLI."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ablesci.system.runtime_paths import ROOT


WORKERS = ("ocr", "asreview")
SKILL = "wenxiantong"


def _skill(install):
    source = ROOT / "ablesci" / "cli" / "skills" / SKILL
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    target = home / "skills" / SKILL
    files = {name: (source / name).read_text(encoding="utf-8").replace("{{KYTDL_ROOT}}", str(ROOT).replace("'", "''"))
             for name in ("SKILL.md", "agents/openai.yaml")}
    if target.exists():
        same = all((target / name).is_file() and (target / name).read_text(encoding="utf-8") == content
                   for name, content in files.items())
        if install and not same:
            raise ValueError(f"已有不同的技能，保留原文件。请先检查 {target}")
        state = "installed" if same else "different"
    elif install:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / SKILL
            for name, content in files.items():
                (staged / name).parent.mkdir(parents=True, exist_ok=True)
                (staged / name).write_text(content, encoding="utf-8")
            staged.rename(target)
        state = "installed"
    else:
        state = "missing"
    return dict(status=state, path=str(target))


def _run(command, timeout=20):
    # Keep pip output and private package-source settings out of logs and agent JSON.
    try:
        return subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _worker(name, install):
    folder = ROOT / (".venv-" + name)
    python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = ROOT / f"requirements-{name}.txt"
    if folder.resolve() != folder or python.parent.resolve() != python.parent:
        raise ValueError(f"可选环境目录重定向，请检查 {folder}")
    if folder.exists() and not (folder / "pyvenv.cfg").is_file():
        raise ValueError(f"保留已有目录，请检查 {folder} 是否为独立 Python 环境")
    if not python.is_file() and install:
        launcher = shutil.which("py") if os.name == "nt" else shutil.which("python3.12")
        command = [launcher, "-3.12"] if os.name == "nt" else [launcher]
        if sys.version_info[:2] == (3, 12):
            command = [sys.executable]
        if not command[0] or not _run([*command, "-I", "-m", "venv", str(folder)], 180):
            raise ValueError(f"创建 {folder.name} 失败，请检查 Python 3.12 和 venv")
    check = [str(python), "-I", "-c",
             "from importlib.metadata import version\nimport sys\n"
             "for pin in sys.argv[1:]:\n name, expected = pin.split('==')\n"
             " if version(name) != expected: sys.exit(1)",
             *(line.strip() for line in requirements.read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.lstrip().startswith("#"))]
    ready = python.is_file() and _run(check)
    if install:
        pip = [str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input"]
        if not ready and not _run([*pip, "install", "-r", str(requirements)], 1200):
            raise ValueError(f"安装 {name} 失败，请检查网络、磁盘空间和 {requirements.name}")
        if not _run(check) or not _run([*pip, "check"], 120):
            raise ValueError(f"可选环境依赖检查失败，请检查 {folder}")
        ready = True
    return dict(status="installed" if ready else "incomplete" if folder.exists() else "missing", path=str(folder))


def run(client, args):
    install = args.action == "install"
    if install and not args.addon:
        raise ValueError("请指定一个组件 codex、ocr 或 asreview")
    names = [args.addon] if args.addon else ["codex", *WORKERS]
    return dict(ok=True, addons={key: _skill(install) if key == "codex" else _worker(key, install)
                                 for key in names}), 0
