"""Task 1 冒烟测试：插件骨架文件齐备且 main.py 语法合法。"""

from __future__ import annotations

import py_compile
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_FILES = (
    ".gitignore",
    "metadata.yaml",
    "requirements.txt",
    "requirements-dev.txt",
    "pyproject.toml",
    "main.py",
)


def test_required_files_exist() -> None:
    for name in REQUIRED_FILES:
        assert (ROOT / name).is_file(), f"缺少必需文件: {name}"


def test_metadata_declares_plugin_identity() -> None:
    content = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    assert "name: astrbot_plugin_steward" in content
    # 只校验版本号存在且是合法语义化版本，不钉死具体数值——
    # 钉死等于每次发版都要顺手改一次测试，改的还是与被测意图无关的一行。
    assert re.search(r"^version: \d+\.\d+\.\d+$", content, re.MULTILINE)
    assert "author: Dracowyn" in content
    assert "aiocqhttp" in content


def test_gitignore_covers_db_artifacts() -> None:
    content = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("__pycache__/", "*.db", "*.db-wal", "*.db-shm"):
        assert pattern in content, f".gitignore 缺少: {pattern}"


def test_main_py_compiles() -> None:
    py_compile.compile(str(ROOT / "main.py"), doraise=True)


def test_webapi_compiles() -> None:
    py_compile.compile(str(ROOT / "core" / "webapi.py"), doraise=True)
