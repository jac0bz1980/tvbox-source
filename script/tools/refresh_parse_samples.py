"""刷新 parse_probe 官方平台测活样本。

用法（项目根执行）：
    python -m script.tools.refresh_parse_samples            # 只检查，不写文件
    python -m script.tools.refresh_parse_samples --write    # 校验后原子写回

候选来源：
- 当前 config/parse_samples.json（先验证旧样本是否仍有效）；
- output/cache/probe_cache.jsonl 中本轮 CMS/T4/VideoProbe 拿到的官方平台播放页。

只有页面能通过 BrowserSniffer 找到媒体候选，且候选通过 `_check_media`
（m3u8 必须读到 #EXTM3U，或 mp4/ts 文件头/Content-Type 正确）才会被采用。
不会把“页面 200”当成有效样本，也不会用单条媒体直链替代播放页。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from script.config.config_loader import load_app_settings  # noqa: E402
from script.service.probe.parse_probe import (  # noqa: E402
    ParseProbe,
    _extract_media_urls,
    _is_direct_media_url,
)
from script.service.probe.parse_samples import (  # noqa: E402
    load_parse_samples,
    platform_for_url,
)
from script.utils.browser_sniffer import (  # noqa: E402
    close_browser_sniffer,
    get_browser_sniffer,
)

_UA = ("Mozilla/5.0 (Linux; Android 13; V2049A Build/TP1A.220624.014; wv) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/116.0.0.0 "
       "Mobile Safari/537.36")
_CACHE_KEYS = ("play_page_url", "sniff_url", "play_url")
_MAJOR = ("qq", "qiyi", "youku", "mgtv", "bilibili")


def _cache_candidates(cache_path: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    if not os.path.exists(cache_path):
        return out
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                extra = (rec.get("site") or {}).get("additional") or {}
                for key in _CACHE_KEYS:
                    url = str(extra.get(key) or "").strip()
                    if not url or _is_direct_media_url(url):
                        continue
                    platform = platform_for_url(url)
                    if platform:
                        out.append((platform, url))
    except Exception:
        return out
    return out


def _candidate_file(path: str) -> List[Tuple[str, str]]:
    """支持 {"qq": ["url"]} 或 ["url1", "url2"] 两种候选文件。"""
    if not path:
        return []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"候选文件读取失败: {path}: {exc}")
    out: List[Tuple[str, str]] = []
    if isinstance(data, dict):
        for platform, urls in data.items():
            if str(platform).startswith("_"):
                continue
            if isinstance(urls, str):
                urls = [urls]
            if not isinstance(urls, list):
                continue
            for url in urls:
                p = platform_for_url(str(url))
                if p:
                    out.append((p, str(url)))
    elif isinstance(data, list):
        for url in data:
            p = platform_for_url(str(url))
            if p:
                out.append((p, str(url)))
    return out


def _dedupe(items: Iterable[Tuple[str, str]], limit_per_platform: int = 12) -> Dict[str, List[str]]:
    """按平台去重候选；同一页面只按 host+path+query 判重（忽略 http/https 差异）。

    旧实现按原始字符串去重，会把 `http://` 与 `https://` 的同一播放页算成两条，
    写回后样本库里出现“同一页占两个名额”，实际覆盖的平台/片子并没有增加。
    """
    by_platform: Dict[str, List[str]] = {}
    seen: dict[str, set] = {}
    for platform, url in items:
        if not platform or not url:
            continue
        try:
            parts = urlsplit(url)
            key = (parts.netloc.lower().lstrip("www."), parts.path, parts.query)
        except Exception:
            key = (url, "", "")
        bucket_seen = seen.setdefault(platform, set())
        if key in bucket_seen:
            continue
        bucket_seen.add(key)
        bucket = by_platform.setdefault(platform, [])
        if len(bucket) < limit_per_platform:
            bucket.append(url)
    return by_platform


_INFRA_STATUS = ("disabled", "busy", "circuit_open", "private_url", "bad_url",
                 "timeout")


def _verify_page(probe: ParseProbe, browser, page: str, timeout: float,
                 retry: bool = True) -> Tuple[Optional[str], str]:
    """校验播放页是否真的能出媒体。

    返回 `(media, verdict)`，verdict 取值：
    - `ok`：拿到可播放媒体；
    - `no_media`：页面正常打开但确实没有媒体（这才是"样本失效"的证据）；
    - `infra`：浏览器池忙/超时/熔断等基础设施问题，**不能**作为样本失效证据。

    区分这两者很重要：批量刷新时浏览器冷启动、队列拥塞会把一个正常页面记成
    timeout，若据此判 dead，整平台样本会被误剔，后续解析器全部退化成
    no_platform_sample。
    """
    if _is_direct_media_url(page):
        return None, "no_media"
    headers = {"User-Agent": _UA, "Referer": page}
    # 这里不要给浏览器传 Referer=页面自身：优酷等站点会把它当成异常请求，
    # 反而返回 no_media。让浏览器使用自然 Referer，媒体校验阶段再带页面 Referer。
    got = browser.sniff(page, referer="", timeout=timeout)
    status = str((got or {}).get("status") or "")
    if status in _INFRA_STATUS:
        if retry and status in ("timeout", "busy", "circuit_open"):
            # 基础设施类失败给一次机会（多半是首次冷启动或队列抖一下）
            got = browser.sniff(page, referer="", timeout=max(timeout, 12.0))
            status = str((got or {}).get("status") or "")
        if status in _INFRA_STATUS:
            return None, "infra"

    candidates: List[str] = []
    for key in ("url", "video_src"):
        u = str(got.get(key) or "")
        if u:
            candidates.append(u)
    for u in got.get("candidates") or []:
        if isinstance(u, str) and u:
            candidates.append(u)

    page_res = probe._request(page, headers, read_body=True)
    if page_res.get("kind") == "http_ok":
        candidates.extend(_extract_media_urls(page_res.get("body", "")))

    seen = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        ok, _reason, final_url = probe._check_media(cand, headers)
        if ok:
            return final_url or cand, "ok"
    return None, "no_media" if status in ("ok", "no_media", "") else "infra"


_POOL_MAX_PER_PLATFORM = 8


def _save_pool(path: str, prev_items: Iterable[Tuple[str, str]],
               by_platform: Dict[str, List[str]], valid: Dict[str, List[str]],
               raw_data: Dict[str, Any]) -> None:
    """把用过的候选合并回候选池，并标注本轮是否验证通过。

    池子的作用是"页面下线时还有备选可换"：官方播放页只有 3 条，一旦全挂就没有
    替换来源，只能等下一次从 cache 里重新捡。池里保留每平台最多 8 条，按
    "最近验证通过 → 最近用过 → 其余"排序，下次刷新优先验通过的备选。
    """
    checked_ok: Dict[str, set] = {}
    for platform, urls in (valid or {}).items():
        checked_ok[platform] = set(urls)

    ok_urls: Dict[str, List[str]] = {}
    for platform, urls in (valid or {}).items():
        ok_urls.setdefault(platform, []).extend(urls)

    merged: Dict[str, List[str]] = {}
    seen: Dict[str, set] = {}
    ordered: List[Tuple[str, str]] = []
    for platform, urls in (valid or {}).items():
        ordered.extend((platform, u) for u in urls)
    for platform, urls in by_platform.items():
        ordered.extend((platform, u) for u in urls)
    ordered.extend(prev_items)

    for platform, url in ordered:
        if not platform or not url:
            continue
        bucket_seen = seen.setdefault(platform, set())
        key = url.split("://", 1)[-1]
        if key in bucket_seen:
            continue
        bucket_seen.add(key)
        bucket = merged.setdefault(platform, [])
        if len(bucket) < _POOL_MAX_PER_PLATFORM:
            bucket.append(url)

    # 保留池里其它平台的条目（本轮没涉及的平台不该被清空）
    for platform, urls in (raw_data.get("_pool") or {}).items():
        for url in urls:
            bucket = merged.setdefault(str(platform), [])
            if len(bucket) >= _POOL_MAX_PER_PLATFORM:
                break
            if str(url) not in bucket:
                bucket.append(str(url))

    payload = {
        "_comment": "官方平台多候选池。刷新时用现有样本优先，失败才从这里补位；"
                    "每平台最多 8 条，越靠前越新（本轮验证通过的排最前）。",
        "_updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "_ok_count": {p: len(v) for p, v in ok_urls.items()},
    }
    payload.update(merged)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        _atomic_write(path, payload)
        counts = {p: len(u) for p, u in merged.items()}
        print(f"[refresh] 候选池已更新 {path} 条数={counts}")
    except Exception as exc:  # noqa: BLE001
        print(f"[refresh] 候选池写入失败 {type(exc).__name__}: {exc}")


def _atomic_write(path: str, data: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="parse_samples_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="校验并刷新 parse_samples.json")
    parser.add_argument("--samples", default="", help="默认 config/parse_samples.json")
    parser.add_argument("--cache", default="", help="默认 output/cache/probe_cache.jsonl")
    parser.add_argument("--candidates", default="", help="额外候选 JSON 文件")
    parser.add_argument("--pool", default="",
                        help="候选池文件，默认 config/parse_samples_pool.json；"
                             "每次刷新会把用过的候选合并回池，供后续轮换")
    parser.add_argument("--max-per-platform", type=int, default=2)
    parser.add_argument("--limit-per-platform", type=int, default=12)
    parser.add_argument("--platforms", default="",
                        help="只处理这些平台（逗号分隔，如 qq,qiyi）；空=全部")
    parser.add_argument("--budget-seconds", type=float, default=0.0,
                        help="总耗时上限（秒），0=不限；超时后停止校验并保留已通过的结果")
    parser.add_argument("--keep-browser", action="store_true",
                        help="不关闭 BrowserSniffer 单例（被工作流内联调用时用，避免关掉主流程的浏览器）")
    parser.add_argument("--write", action="store_true", help="校验通过后原子写回")
    args = parser.parse_args(argv)

    only = [p.strip() for p in str(args.platforms or "").split(",") if p.strip()]
    targets = [p for p in _MAJOR if not only or p in only]

    settings = load_app_settings()
    samples_path = args.samples or os.path.join(settings.config_dir, "parse_samples.json")
    cache_path = args.cache or os.path.join(settings.output_dir, "cache", "probe_cache.jsonl")

    old = load_parse_samples(samples_path, settings.config_dir)
    raw_data: Dict[str, Any] = {}
    try:
        raw_data = json.loads(Path(samples_path).read_text(encoding="utf-8"))
    except Exception:
        raw_data = {}

    pool_path = args.pool or os.path.join(settings.config_dir, "parse_samples_pool.json")
    pool_items = _candidate_file(pool_path) if os.path.exists(pool_path) else []

    candidates: List[Tuple[str, str]] = []
    # 顺序：现有样本 → 候选池 → 缓存 → 额外候选文件。
    # 现有样本先验（它们才是正在用的），池只用来"补位"：旧样本掉了几条就从池里补几条，
    # 池是长期积累的多候选池（每平台最多 8 条），避免页面一下线就没有备选可换。
    for platform, urls in old.items():
        candidates.extend((platform, u) for u in urls)
    candidates.extend(pool_items)
    candidates.extend(_cache_candidates(cache_path))
    candidates.extend(_candidate_file(args.candidates))
    by_platform = _dedupe(candidates, max(2, args.limit_per_platform))

    browser = get_browser_sniffer(
        enabled=True,
        workers=settings.browser_sniff_workers,
        timeout=settings.browser_sniff_timeout,
        channel=settings.browser_channel,
    )
    probe = ParseProbe(
        timeout=settings.PARSE_TEST_TIMEOUT,
        workers=max(1, settings.parse_thread_pool),
        type0_workers=settings.parse_type0_workers,
        config_dir=settings.config_dir,
        samples_path=samples_path,
        browser_sniffer=browser,
        browser_timeout=settings.browser_sniff_timeout,
    )
    if not browser.available:
        print("[refresh] 浏览器不可用，无法校验样本；未写文件。")
        return 2

    valid: Dict[str, List[str]] = {}
    stats: Dict[str, Dict[str, int]] = {}
    t_start = time.monotonic()
    budget = float(args.budget_seconds or 0.0)
    # 冷启动预热：把 Chrome 启动成本挪出第一条样本的超时预算，否则首条很容易
    # 记成 timeout 并触发 host 熔断（3 次即整 host 放弃）。
    warm_t0 = time.monotonic()
    warmed = False
    if hasattr(browser, "warmup"):
        try:
            warmed = bool(browser.warmup(30.0))
        except Exception:  # noqa: BLE001
            warmed = False
    print(f"[refresh] 浏览器预热={'ok' if warmed else 'failed'} 耗时={time.monotonic() - warm_t0:.1f}s")
    try:
        for platform in targets:
            urls = by_platform.get(platform, [])
            if not urls:
                print(f"[refresh] {platform}: 无候选")
                continue
            if budget and time.monotonic() - t_start > budget:
                print(f"[refresh] 已达总预算 {budget:.0f}s，跳过 {platform}")
                continue
            found: List[str] = []
            checked = 0
            skipped_budget = 0
            infra = 0
            old_urls = set(old.get(platform) or [])
            new_found = 0
            # 需要凑够多少条：至少维持 --max-per-platform（默认 2），旧样本更多时
            # 保持旧条数（不裁剪）。旧样本全有效且已凑满就停，不去白验池里的备选。
            need = max(len(old_urls), max(1, args.max_per_platform))
            page_timeout = float(settings.browser_sniff_timeout)
            # 旧样本仍然有效时保留，不因为 --max-per-platform 设成 2 就把 3 条裁到 2 条：
            # 裁剪只会降低样本多样性，让"页面临时抽风"更容易被算成平台失效。
            for page in urls:
                if budget:
                    left = budget - (time.monotonic() - t_start)
                    if left <= 0:
                        print(f"[refresh] {platform}: 预算用尽，停止校验")
                        break
                    # 剩余时间连一个页面的超时预算都不够时，开验也是必然超时，
                    # 只会白占一个 checked 并给 dead 判定贡献假证据。
                    if left < page_timeout * 0.8:
                        skipped_budget += 1
                        print(f"[refresh] {platform}: 剩余 {left:.0f}s 不足以验下一条，停止")
                        break
                media, verdict = _verify_page(probe, browser, page, page_timeout)
                if verdict == "infra":
                    # 浏览器池忙/超时/熔断不算"验过这条样本"
                    infra += 1
                    print(f"[refresh] {platform}: INFRA {page}")
                    continue
                checked += 1
                if media:
                    # 样本统一用 https，避免同页 http/https 两个候选各占一个名额
                    page = "https://" + page[len("http://"):] if page.startswith("http://") else page
                    found.append(page)
                    if page not in old_urls:
                        new_found += 1
                    print(f"[refresh] {platform}: OK {page} -> {media[:120]}")
                else:
                    print(f"[refresh] {platform}: FAIL {page}")
                if len(found) >= need or (new_found >= max(1, args.max_per_platform) and found):
                    break
            valid[platform] = found
            # dead 只在"至少验了 2 条候选且全失败"时才置 True：
            # 自动刷新带预算、可能只验了 1 条就收工，不能凭一条的失败把整平台样本剔掉。
            # infra 失败不计入 checked，避免浏览器抖动把整平台判死；若这轮出现过
            # infra 失败，判死门槛提高到 3 条，进一步降低误判。
            dead_flag = bool(not found and (checked >= 3 or (checked >= 2 and infra == 0)))
            # 与本轮冲突的"上一轮证据"优先：7 天内该平台刚验过有效样本，这一轮全失败
            # 更可能是站点临时限流/风控（实测 youku 隔一轮就从 4/4 变成 0/6），
            # 记 suspect 而不是 dead，避免把整平台样本剔掉。
            prev = (raw_data.get("_validated") or {}).get(platform)
            suspect = False
            if dead_flag and isinstance(prev, dict) and int(prev.get("valid") or 0) > 0:
                try:
                    prev_at = datetime.fromisoformat(str(prev.get("at") or "").replace("Z", "+00:00"))
                    if prev_at.tzinfo is None:
                        prev_at = prev_at.replace(tzinfo=timezone.utc)
                    age_d = (datetime.now(timezone.utc) - prev_at.astimezone(timezone.utc)).days
                except Exception:  # noqa: BLE001
                    age_d = 999
                if age_d <= 7:
                    dead_flag = False
                    suspect = True
            stats[platform] = {"checked": checked, "valid": len(found),
                               "infra": infra,
                               "dead": dead_flag,
                               "suspect": suspect,
                               "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")}
    finally:
        if not args.keep_browser:
            close_browser_sniffer(3)

    new_data: Dict[str, Any] = {}
    for key, value in raw_data.items():
        if str(key).startswith("_"):
            new_data[key] = value
            continue
        platform = platform_for_url(value[0]) if isinstance(value, list) and value else ""
        if platform and platform in valid and valid[platform]:
            new_data[platform] = list(valid[platform])
        else:
            new_data[key] = value
    for platform in _MAJOR:
        if valid.get(platform):
            new_data[platform] = list(valid[platform])

    new_data["_updated_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    new_data["_source"] = "cache+official_samples"
    # 部分刷新（--platforms / 预算用尽）时，没轮到校验的平台保留上一轮结论，
    # 避免把"这轮没测"写成"这轮 0 有效"，导致下次加载把它们整批剔掉。
    prev_validated = raw_data.get("_validated")
    merged = dict(prev_validated) if isinstance(prev_validated, dict) else {}
    merged.update(stats)
    new_data["_validated"] = merged

    print("[refresh] 结果:", json.dumps(stats, ensure_ascii=False))
    if args.write:
        _atomic_write(samples_path, new_data)
        print(f"[refresh] 已写入 {samples_path}")
        _save_pool(pool_path, pool_items, by_platform, valid, raw_data)
    else:
        print("[refresh] 只检查未写入；加 --write 才会更新。")
    return 0 if any(valid.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
