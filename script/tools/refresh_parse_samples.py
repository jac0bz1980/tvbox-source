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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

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
    by_platform: Dict[str, List[str]] = {}
    seen: set[str] = set()
    for platform, url in items:
        if not platform or not url or url in seen:
            continue
        seen.add(url)
        bucket = by_platform.setdefault(platform, [])
        if len(bucket) < limit_per_platform:
            bucket.append(url)
    return by_platform


def _verify_page(probe: ParseProbe, browser, page: str, timeout: float) -> Optional[str]:
    """返回第一个通过 _check_media 的媒体地址；失败返回 None。"""
    if _is_direct_media_url(page):
        return None
    headers = {"User-Agent": _UA, "Referer": page}
    # 这里不要给浏览器传 Referer=页面自身：优酷等站点会把它当成异常请求，
    # 反而返回 no_media。让浏览器使用自然 Referer，媒体校验阶段再带页面 Referer。
    got = browser.sniff(page, referer="", timeout=timeout)
    if not isinstance(got, dict) or got.get("status") in (
            "disabled", "busy", "circuit_open", "private_url", "bad_url"):
        return None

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
            return final_url or cand
    return None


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
    parser.add_argument("--max-per-platform", type=int, default=2)
    parser.add_argument("--limit-per-platform", type=int, default=12)
    parser.add_argument("--write", action="store_true", help="校验通过后原子写回")
    args = parser.parse_args(argv)

    settings = load_app_settings()
    samples_path = args.samples or os.path.join(settings.config_dir, "parse_samples.json")
    cache_path = args.cache or os.path.join(settings.output_dir, "cache", "probe_cache.jsonl")

    old = load_parse_samples(samples_path, settings.config_dir)
    raw_data: Dict[str, Any] = {}
    try:
        raw_data = json.loads(Path(samples_path).read_text(encoding="utf-8"))
    except Exception:
        raw_data = {}

    candidates: List[Tuple[str, str]] = []
    for platform, urls in old.items():
        candidates.extend((platform, u) for u in urls)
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
    try:
        for platform in _MAJOR:
            urls = by_platform.get(platform, [])
            if not urls:
                print(f"[refresh] {platform}: 无候选")
                continue
            found: List[str] = []
            checked = 0
            for page in urls:
                checked += 1
                media = _verify_page(probe, browser, page, settings.browser_sniff_timeout)
                if media:
                    found.append(page)
                    print(f"[refresh] {platform}: OK {page} -> {media[:120]}")
                else:
                    print(f"[refresh] {platform}: FAIL {page}")
                if len(found) >= max(1, args.max_per_platform):
                    break
            valid[platform] = found
            stats[platform] = {"checked": checked, "valid": len(found)}
    finally:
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
    new_data["_validated"] = stats

    print("[refresh] 结果:", json.dumps(stats, ensure_ascii=False))
    if args.write:
        _atomic_write(samples_path, new_data)
        print(f"[refresh] 已写入 {samples_path}")
    else:
        print("[refresh] 只检查未写入；加 --write 才会更新。")
    return 0 if any(valid.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
