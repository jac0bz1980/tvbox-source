"""
tools/asset_dedupe_cleanup.py —— 清理 output/spider 下“同内容多副本”的历史文件。

背景：第四十三批引入内容寻址去重后，早期仍可能残留同名内容的多个副本
（旧命名 `<url md5>_<站名>.jar`、或并发写入的不同 slug 文件）。本工具按
sha256 分组，每组只保留一个：优先保留被导出 JSON 引用的那个，其次保留
`<sha8>_<原文件名>` 命名，其余删除并同步内容索引。

用法：
    python3 -m script.tools.asset_dedupe_cleanup --dry-run   # 只看不删
    python3 -m script.tools.asset_dedupe_cleanup             # 实际删除
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from script.service.probe import asset_index  # noqa: E402
from script.utils.log_helper import log_info, log_warn  # noqa: E402

DIRS = ("jar", "js", "py")


def _pick(files: list[str], refs: set[str], sha8: str) -> str:
    """引用的优先；其次 `<sha8>_` 命名；否则体积最小的那个（等价内容，随意）。"""
    referenced = [f for f in files if os.path.basename(f) in refs]
    if referenced:
        return referenced[0]
    prefixed = [f for f in files if os.path.basename(f).lower().startswith(sha8 + "_")]
    if prefixed:
        return sorted(prefixed, key=len)[0]
    return sorted(files, key=lambda p: os.path.getsize(p))[0]


def _repair_cache(dry_run: bool = False) -> int:
    """把探测缓存里已失效的 jar_path/js_path/py_path 改指同 URL/同内容的现存副本。"""
    cache = os.path.join(asset_index.OUTPUT_ROOT, "cache", "probe_cache.jsonl")
    fixed = 0
    try:
        with open(cache, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except OSError as e:
        log_warn(f"[repair] 读缓存失败 {cache}: {e}")
        return 0
    out = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        s = d.get("site") or {}
        a = s.get("additional") or {}
        for kind, field in (("jar", "jar"), ("js", "api"), ("py", "api")):
            p = str(a.get(kind + "_path") or "")
            if not p or os.path.isfile(p):
                continue
            url = str(s.get(field) or "").split(";md5;")[0]
            hit = ""
            chk = a.get("jar_check") or {}
            if kind == "jar" and chk.get("md5"):
                hit = asset_index.lookup_md5(chk["md5"])
            hit = hit or asset_index.lookup_url(url) or asset_index.lookup_sha(str(a.get("sha256") or ""))
            if hit and os.path.isfile(hit):
                a[kind + "_path"] = hit
                if kind == "jar" and isinstance(chk, dict):
                    chk["final_path"] = hit
                fixed += 1
        out.append(json.dumps(d, ensure_ascii=False) + "\n")
    log_info(f"[repair] 失效路径改指 {fixed} 个" + ("（dry-run 未写入）" if dry_run else ""))
    if fixed and not dry_run:
        tmp = cache + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(out)
        os.replace(tmp, cache)
    return fixed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印，不删除")
    ap.add_argument("--repair-cache", action="store_true",
                    help="只修复探测缓存里失效的本地路径（按 URL/内容找回现存副本）")
    args = ap.parse_args()

    if args.repair_cache:
        _repair_cache(args.dry_run)
        return 0

    refs = asset_index.collect_refs()
    removed = freed = groups = 0
    repl: dict[str, str] = {}

    for sub in DIRS:
        d = os.path.join(asset_index.OUTPUT_ROOT, "spider", sub)
        if not os.path.isdir(d):
            continue
        by_sha: dict[str, list[str]] = defaultdict(list)
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            try:
                sha, _md5 = asset_index.file_hashes(p)
            except OSError:
                continue
            by_sha[sha].append(p)
        for sha, files in by_sha.items():
            if len(files) < 2:
                continue
            referenced = [f for f in files if os.path.basename(f) in refs]
            if len(referenced) > 1:
                # 多个副本都被当前导出 JSON 引用：删任何一个都会造成死链，交给下一轮重新导出后再清
                log_warn(f"[cleanup] 跳过 {sha[:8]}：有 {len(referenced)} 个副本仍被引用")
                continue
            groups += 1
            keep = referenced[0] if referenced else _pick(files, refs, sha[:8])
            for p in files:
                if os.path.abspath(p) == os.path.abspath(keep):
                    continue
                size = os.path.getsize(p)
                if args.dry_run:
                    log_info(f"[dry-run] {os.path.basename(p)} -> 保留 {os.path.basename(keep)}")
                    continue
                try:
                    os.remove(p)
                    removed += 1
                    freed += size
                    log_info(f"[cleanup] 删除重复副本 {os.path.basename(p)}（保留 {os.path.basename(keep)}）")
                    # 探测缓存里 additional 记的是旧副本路径：删完必须同步改指幸存文件，
                    # 否则该站点下一轮导出会因"本地文件不存在"退回上游 URL。
                    repl[os.path.basename(p)] = os.path.basename(keep)
                except OSError as e:
                    log_warn(f"[cleanup] 删除失败 {p}: {e}")
            if not args.dry_run and os.path.isfile(keep):
                asset_index.register_file(
                    keep, os.path.splitext(keep)[1].lower(), sha,
                    asset_index.file_hashes(keep)[1], "", "")

    if not args.dry_run and repl:
        cache = os.path.join(asset_index.OUTPUT_ROOT, "cache", "probe_cache.jsonl")
        try:
            with open(cache, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read()
            for old, new in repl.items():
                text = text.replace(old, new)
            tmp = cache + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, cache)
            log_info(f"[cleanup] 探测缓存已改指幸存副本 {len(repl)} 处")
        except OSError as e:
            log_warn(f"[cleanup] 探测缓存改写失败 {cache}: {e}")

    log_info(f"同内容分组 {groups} 个，删除 {removed} 个副本，释放 {freed / 1048576:.1f} MB"
             if not args.dry_run else f"同内容分组 {groups} 个（dry-run 未删除）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
