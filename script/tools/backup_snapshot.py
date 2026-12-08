"""改码前快照工具：把要动的代码目录整体复制到 backup/ 下，便于一键回退。

用法：
    # 默认快照 script / config / .github / README.md
    python -m script.tools.backup_snapshot --tag 第三十三批-性能优化

    # 只备份这次要改的文件
    python -m script.tools.backup_snapshot --paths script/service/probe/parse_probe.py

    # 查看已有快照
    python -m script.tools.backup_snapshot --list

设计约定（与项目里 backup/rollback-1205* 的历史目录保持一致）：
- 目录名 `backup/rollback-<时间戳>[-标签]`，时间戳精确到秒，天然按顺序排列；
- 每次都写 `_MANIFEST.json`：记录时间、源目录、文件列表与 sha1，回退后可核对；
- 工具只负责"复制"，不做删除/覆盖还原，回退动作由人确认后手工执行，
  避免误把新改动覆盖掉。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BACKUP_ROOT = os.path.join(PROJECT_ROOT, "backup")

DEFAULT_PATHS = [
    "script",
    "config",
    ".github",
    "README.md",
    "DOCKER.md",
]

# 不进快照的目录/文件：缓存、产物、快照本身、解释器缓存。
_IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", "backup",
                "output", ".git", ".idea", ".vscode", "node_modules"}
_IGNORE_SUFFIX = (".pyc", ".pyo", ".log", ".tmp")


def _sha1(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_files(root: str):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS]
        for name in files:
            if name.endswith(_IGNORE_SUFFIX):
                continue
            yield os.path.join(base, name)


def snapshot(tag: str, paths: list[str]) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"rollback-{stamp}" + (f"-{tag}" if tag else "")
    dest_root = os.path.join(BACKUP_ROOT, name)
    os.makedirs(dest_root, exist_ok=False)

    entries = []
    total_bytes = 0
    copied = 0
    for rel in paths:
        src = os.path.join(PROJECT_ROOT, rel)
        if not os.path.exists(src):
            print(f"[skip] 不存在: {rel}")
            continue
        dst = os.path.join(dest_root, rel)
        if os.path.isdir(src):
            shutil.copytree(
                src, dst, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(*_IGNORE_DIRS, "*.pyc", "*.pyo", "*.log", "*.tmp"),
            )
            files = list(_iter_files(src))
        else:
            os.makedirs(os.path.dirname(dst) or dest_root, exist_ok=True)
            shutil.copy2(src, dst)
            files = [src]
        for f in files:
            copied += 1
            total_bytes += os.path.getsize(f)
            entries.append({
                "path": os.path.relpath(f, PROJECT_ROOT).replace("\\", "/"),
                "size": os.path.getsize(f),
                "sha1": _sha1(f),
            })
        print(f"[ok] {rel}  文件={len(files)}")

    manifest = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tag": tag,
        "source_root": PROJECT_ROOT,
        "paths": paths,
        "file_count": copied,
        "total_bytes": total_bytes,
        "files": entries,
    }
    with open(os.path.join(dest_root, "_MANIFEST.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)

    print(f"\n快照完成：{dest_root}")
    print(f"文件数={copied} 体积={total_bytes / 1024 / 1024:.2f} MB")
    print("回退（确认后再执行，会覆盖当前文件）：")
    print(f'  robocopy "{dest_root}" "{PROJECT_ROOT}" /E /XD backup output __pycache__ /XF _MANIFEST.json')
    return dest_root


def list_snapshots() -> None:
    if not os.path.isdir(BACKUP_ROOT):
        print("还没有任何快照")
        return
    rows = []
    for name in sorted(os.listdir(BACKUP_ROOT), reverse=True):
        manifest_path = os.path.join(BACKUP_ROOT, name, "_MANIFEST.json")
        if not os.path.isfile(manifest_path):
            rows.append((name, "?", "?"))
            continue
        try:
            with open(manifest_path, encoding="utf-8") as f:
                m = json.load(f)
            rows.append((name, m.get("created_at", ""), m.get("file_count", 0)))
        except Exception:  # noqa: BLE001
            rows.append((name, "?", "?"))
    for name, created, count in rows:
        print(f"{name:<42} {created:<26} 文件={count}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="改码前快照，便于回退")
    ap.add_argument("--tag", default="", help="快照标签，进目录名")
    ap.add_argument("--paths", nargs="*", default=None,
                    help="相对项目根的要备份路径；默认整个 script/config/.github/README")
    ap.add_argument("--list", action="store_true", help="列出已有快照")
    args = ap.parse_args(argv)
    if args.list:
        list_snapshots()
        return 0
    paths = args.paths or DEFAULT_PATHS
    snapshot(args.tag, paths)
    return 0


if __name__ == "__main__":
    sys.exit(main())
