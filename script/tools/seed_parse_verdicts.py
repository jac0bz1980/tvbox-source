"""用历史全量统计给 ParseProbe 的跨轮记忆打底。

用法：
    python -m script.tools.seed_parse_verdicts output/parse_stats_20261205_b27.json \
        output/parse_stats_20261205_b28.json

做两件事：
1. 把每次全量里"官方平台样本确实没有媒体活动"的记录，累加到 region 计数
   （key = 解析器域名|平台）；
2. 把每次全量的 gated 结论写进 vote 历史。

目的是让 ``output/cache/parse_verdicts.json`` 从一开始就有真实历史，
不用等三轮全量才生效。重复执行同一份文件会重复累加，按需清空文件后重来。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from script.config.config_loader import OUTPUT_DIR  # noqa: E402
from script.service.probe.parse_verdict_store import (  # noqa: E402
    ParseVerdictStore, NO_MEDIA_REASONS,
)


def _host(url: str) -> str:
    try:
        from urllib.parse import urlsplit
        return (urlsplit(url or "").hostname or "").lower()
    except Exception:
        return ""


def main() -> int:
    paths = [p for p in sys.argv[1:] if p and not p.startswith("-")]
    if not paths or any(p.startswith("-") for p in sys.argv[1:]):
        print(__doc__)
        return 2
    store = ParseVerdictStore(
        os.path.join(OUTPUT_DIR, "cache", "parse_verdicts.json"))
    n_region = n_vote = 0
    for path in paths:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        rows = data.get("rows") if isinstance(data, dict) else data
        # 同一份全量里，同域名的多条解析器会重复命中同一个 key，
        # 计数必须按"每轮每 key 一次"去重，否则 3 轮门槛形同虚设。
        region_once = set()
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "")
            host = _host(url)
            status = str(row.get("status") or "")
            reason = str(row.get("reason") or "")
            if status in ("alive", "verified_single"):
                continue
            for t in row.get("tried") or []:
                if not isinstance(t, dict):
                    continue
                if str(t.get("media_reason") or "") in NO_MEDIA_REASONS:
                    platform = str(t.get("platform") or "")
                    key = (host, platform)
                    if key in region_once:
                        continue
                    region_once.add(key)
                    if store.region_bump(host, platform):
                        n_region += 1
            if status == "gated" and reason:
                store.vote_add(url, reason)
                n_vote += 1
            elif status:
                store.vote_add(url, status)
    store.save()
    print(f"已写入 {store.path}：region 累加 {n_region} 条，gated 投票 {n_vote} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
