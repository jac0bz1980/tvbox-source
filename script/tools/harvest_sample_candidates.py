"""补充官方平台候选池里的"备选播放页"。

背景：`config/parse_samples.json` 每个平台只有 3 条官方播放页，页面一下线就没有
可替换的来源，解析器探测只能退化成 `no_platform_sample`。候选池
（`config/parse_samples_pool.json`）由刷新工具在每轮校验后自动积累（来自现有样本 +
probe 缓存），但 qq/爱奇艺/优酷/芒果/哔哩哔哩的 **公开播放页链接** 本身很难从首页
静态抓取（都是 JS 渲染），能稳定自动补充的只有哔哩哔哩：它提供了公开的热门列表
接口，返回 bvid，可直接拼成播放页。

用法：

    python -m script.tools.harvest_sample_candidates --write
    python -m script.tools.harvest_sample_candidates --platforms bilibili --limit 8 --write

只补充候选池，不动 `parse_samples.json`；候选是否可用仍由
`refresh_parse_samples` 实际嗅探决定。
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Dict, List

import requests

from script.config.config_loader import load_app_settings
from script.service.probe.parse_samples import platform_for_url

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_POOL_MAX = 8


def _harvest_bilibili(limit: int) -> List[str]:
    """哔哩哔哩公开热门列表：/x/web-interface/popular。"""
    out: List[str] = []
    headers = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}
    for pn in (1, 2):
        if len(out) >= limit:
            break
        try:
            resp = requests.get(
                "https://api.bilibili.com/x/web-interface/popular",
                params={"ps": 20, "pn": pn}, headers=headers, timeout=8)
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            print(f"[harvest] bilibili 第{pn}页失败 {type(exc).__name__}: {exc}")
            continue
        for item in ((data.get("data") or {}).get("list") or []):
            bvid = str(item.get("bvid") or "").strip()
            if not bvid:
                continue
            url = f"https://www.bilibili.com/video/{bvid}"
            if url not in out:
                out.append(url)
            if len(out) >= limit:
                break
    return out


_HARVESTERS = {
    # 其余平台的播放页链接只能从 probe 缓存/人工提供里积累：首页与榜单都是 JS 渲染，
    # 纯 requests 抓不到带 id 的播放页 URL；没有稳定公开接口，不硬凑。
    "bilibili": _harvest_bilibili,
}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="补充官方平台候选池的备选播放页")
    parser.add_argument("--pool", default="", help="默认 config/parse_samples_pool.json")
    parser.add_argument("--platforms", default="", help="逗号分隔，默认 bilibili")
    parser.add_argument("--limit", type=int, default=_POOL_MAX, help="每平台目标条数")
    parser.add_argument("--write", action="store_true", help="写回候选池")
    args = parser.parse_args(argv)

    settings = load_app_settings()
    pool_path = args.pool or os.path.join(settings.config_dir, "parse_samples_pool.json")
    targets = [p.strip() for p in str(args.platforms or "bilibili").split(",") if p.strip()]

    pool: Dict[str, List[str]] = {}
    if os.path.exists(pool_path):
        try:
            raw = json.loads(open(pool_path, encoding="utf-8").read())
            pool = {str(k): [str(u) for u in v] for k, v in raw.items()
                    if not str(k).startswith("_") and isinstance(v, list)}
        except Exception as exc:  # noqa: BLE001
            print(f"[harvest] 候选池读取失败 {type(exc).__name__}: {exc}")
            pool = {}

    added = 0
    for platform in targets:
        fn = _HARVESTERS.get(platform)
        if fn is None:
            print(f"[harvest] {platform}: 没有可用的公开接口，跳过（靠缓存/人工补充）")
            continue
        bucket = pool.setdefault(platform, [])
        for url in fn(max(1, args.limit)):
            if platform_for_url(url) != platform:
                continue
            if url in bucket:
                continue
            if len(bucket) >= _POOL_MAX:
                break
            bucket.append(url)
            added += 1
            print(f"[harvest] {platform}: +{url}")
        print(f"[harvest] {platform}: 共 {len(bucket)} 条")

    if not args.write:
        print("[harvest] 只检查未写入；加 --write 才更新候选池")
        return 0
    if not added:
        print("[harvest] 没有新增候选，未写文件")
        return 0

    payload = {
        "_comment": "官方平台多候选池（含自动补充的备选播放页）。刷新时优先验现有样本，"
                    "失败才从这里补位；每平台最多 8 条。",
        "_updated_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    payload.update(pool)
    tmp = pool_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, pool_path)
    print(f"[harvest] 已写入 {pool_path}（新增 {added} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
