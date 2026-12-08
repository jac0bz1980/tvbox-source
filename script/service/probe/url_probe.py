"""
URL / CSP 连通性探测（第一层：只做可达性 + 延迟，不做结构校验）

1. type=3 + api 后缀 .py/.js → 外部脚本爬虫：探测 api 脚本 url
2. type=4 T4 直链站点：api 本身就是视频直链，只测连通性，记 probe_level=700，
   play_url/play_lines 交给第三层 VideoProbe 测速
3. 普通 type=3 CSP：探测 jar 链接
4. 所有带 ext 网络地址的站点：ext 按逗号/分号拆分多链接，逐个探测
   - 跳过含 127.0.0.1 的链接；非网络地址（如纯 "1"、JSON 串、本地路径）不计入
   - 任一子链接可达即 ext 整体 ok；延迟取可达子链接中的最小值
5. 存活规则（与 api / jar 一致）：api 或 jar 可达 **且** ext 可达
6. item.latency = max(api/jar 延迟, ext 延迟)；分别写 additional["api_latency"] /
   ["jar_latency"] / ["ext_latency"] 便于排查；最后按 latency 从低到高排序

结构校验（jar 静态 / py / js 真跑）交给 JarProbe / ScriptProbe。

性能约定（原实现按站点串行、每个链接 HEAD 根路径、带 2 次重试）：
- 两阶段：先把所有站点的 api/jar/ext 链接收集去重，再交给 UrlProber **按 URL 并发探测**
  （同一 jar/ext 被多个站点引用时只请求一次）；
- 探测真实 URL（GET + Range 取响应头），不再退化为 `scheme://host/`，根路径 200 / 文件 404
  的情况不会被误判；
- 探测 session 不重试、连接段限 4s，死链快速失败；证书异常不判死。
"""
import time
from typing import Any, Dict, List, Tuple

from script.service.probe.base_probe import BaseProbe
from script.service.probe import score
from script.service.probe.url_probe_helper import UrlProber, FAIL_LAT
from script.utils.log_helper import log_info, log_warn
from script.utils.url_safety import is_safe_http_url, normalize_url


class UrlProbe(BaseProbe):
    def __init__(self, timeout: int = 4, workers: int = 16, cache_path: str = ""):
        self.timeout = timeout
        self.workers = max(1, int(workers))
        self.prober = UrlProber(timeout=timeout, workers=self.workers, cache_path=cache_path)

    # ---------------- 基础工具 ----------------
    @staticmethod
    def _is_valid_url(url_str: Any) -> bool:
        return is_safe_http_url(url_str, resolve_dns=True)

    @staticmethod
    def _ext_targets(ext_raw: Any) -> List[str]:
        """ext 拆分成需要探测的网络链接（归一化、跳过私网/本地与非 http）。"""
        if not isinstance(ext_raw, str) or not ext_raw.strip():
            return []
        raw_links = [x.strip() for x in ext_raw.replace(";", ",").split(",") if x.strip()]
        out = []
        for raw in raw_links:
            normalized = normalize_url(raw)
            if normalized and is_safe_http_url(normalized, resolve_dns=True):
                out.append(normalized)
        return out

    @staticmethod
    def _jar_url_of(item: Any) -> str:
        jar_raw = getattr(item, "jar", "") or ""
        return jar_raw.split(";md5;")[0].strip() if isinstance(jar_raw, str) else ""

    @staticmethod
    def _is_external_script_spider(item: Any) -> bool:
        api_url = getattr(item, "api", None) or ""
        return (getattr(item, "type", 0) == 3 and isinstance(api_url, str)
                and api_url.strip().lower().endswith((".py", ".js")))

    # ---------------- 主流程：两阶段 ----------------
    def run(self, item_list: List[Any]) -> List[Any]:
        t0 = time.perf_counter()
        total = len(item_list)

        # ---------- 阶段 1：收集任务与待测 URL（纯本地计算） ----------
        plans: List[Dict[str, Any]] = []
        all_urls: List[str] = []
        for item in item_list:
            additional = getattr(item, "additional", None)
            if additional is None:
                additional = {}
                item.additional = additional

            ext_raw = getattr(item, "ext", None)
            ext_targets = self._ext_targets(ext_raw)
            external_script = self._is_external_script_spider(item)
            is_t4 = getattr(item, "type", 0) == 4
            main_url = ""
            jar_fallback_ok = False

            if is_t4:
                api_url = normalize_url((getattr(item, "api", None) or "").strip())
                if api_url and self._is_valid_url(api_url):
                    main_url = api_url
            elif external_script:
                api_url = normalize_url((getattr(item, "api", None) or "").strip())
                if api_url and self._is_valid_url(api_url):
                    main_url = api_url
            else:
                jar_url = normalize_url(self._jar_url_of(item))
                jar_raw = getattr(item, "jar", None)
                if jar_url and self._is_valid_url(jar_url):
                    main_url = jar_url
                elif isinstance(jar_raw, str) and jar_raw.strip():
                    # 只写了 `;md5;hash` 或本地路径：无法做连通性判定，放行（避免误杀）
                    jar_fallback_ok = True

            if main_url:
                all_urls.append(main_url)
            all_urls.extend(ext_targets)
            plans.append({
                "item": item, "key": getattr(item, "key", ""),
                "external": external_script, "t4": is_t4, "main_url": main_url,
                "jar_fallback_ok": jar_fallback_ok,
                "jar_raw": getattr(item, "jar", None), "ext_raw": ext_raw,
                "ext_targets": ext_targets,
            })

        uniq = len(set(all_urls))
        log_info(f"[UrlProbe] 开始探测：站点={total} 待测链接={len(all_urls)} 唯一链接={uniq} "
                 f"并发={self.workers} 连接超时={self.prober.connect_timeout}s 读超时={self.timeout}s")

        # ---------- 阶段 2：按 URL 并发探测（去重 + 缓存） ----------
        results: Dict[str, Tuple[bool, float, str]] = self.prober.probe_many(
            all_urls, progress_every=50, label="UrlProbe")

        # ---------- 阶段 3：按站点做判定（纯本地，毫秒级） ----------
        result: List[Any] = []
        drop_main = 0
        ext_degraded = 0

        for p in plans:
            item = p["item"]
            additional = item.additional
            key = p["key"]
            ext_raw = p["ext_raw"]
            ext_targets = p["ext_targets"]

            # ext 汇总
            if ext_targets:
                oks = [(url, results[url]) for url in ext_targets if results.get(url, (False,))[0]]
                ext_ok = bool(oks)
                ext_lat = min(r[1] for _, r in oks) if oks else FAIL_LAT
                additional["ext_latency"] = ext_lat if ext_ok else None
                additional["ext_status"] = "ok" if ext_ok else "unreachable"
                ext_n = len(ext_targets)
            else:
                ext_ok, ext_lat, ext_n = True, 0.0, 0
                additional["ext_latency"] = None
                additional["ext_status"] = "none"

            # --- T4 直链站点：api 即视频直链，只做 L1 连通性判定，直达即记 700 ---
            if p["t4"]:
                additional["probe_kind"] = "t4"
                if not p["main_url"]:
                    log_warn(f"🗑T4站点api为空或非 http，剔除 key={key}")
                    drop_main += 1
                    continue
                ok, lat, reason = results.get(p["main_url"], (False, FAIL_LAT, "miss"))
                if not ok:
                    log_warn(f"🗑T4直链不可达[{reason}]，剔除 key={key} api={p['main_url'][:80]}")
                    drop_main += 1
                    continue
                item.latency = lat
                additional["net_reachable"] = True
                additional["probe_level"] = score.LEVEL_USABLE
                additional["probe_status"] = "ok"
                additional["probe_steps"] = {"t4": "ok"}
                additional["probe_bits"] = {"u": 7, "b": 0, "sig": "T4"}
                additional["probe_msg"] = f"t4 直链可达 level={score.LEVEL_USABLE} latency={lat:.3f}s"
                # 直链即播放地址，交第三层测速；不做探测剔除
                additional["play_url"] = p["main_url"]
                additional["play_lines"] = [{"flag": "t4", "url": p["main_url"]}]
                additional["probe_layers"] = {"network": "ok"}
                result.append(item)
                log_info(f"✅T4直链可达 key={key} latency={lat:.3f}s")
                continue

            # --- 外部 py/js 脚本爬虫：api + ext ---
            if p["external"]:
                ok, lat, reason = results.get(p["main_url"], (False, FAIL_LAT, "miss"))
                additional["api_latency"] = lat if ok else None
                if not ok:
                    log_warn(f"🗑外部脚本爬虫 api 不可达[{reason}]，剔除 key={key} api={p['main_url']}")
                    drop_main += 1
                    continue
                if not ext_ok:
                    log_warn(f"⚠外部脚本爬虫 ext 不可达，保留并降级 key={key} ext={ext_raw}")
                    ext_degraded += 1
                item.latency = max(lat, ext_lat if (ext_n and ext_ok) else 0.0)
                additional["net_reachable"] = True
                additional["probe_layers"] = {"network": "ok"}
                result.append(item)
                log_info(f"✅外部脚本爬虫 key={key} api={lat:.3f}s "
                         f"ext={ext_lat if (ext_n and ext_ok) else '-'}")
                continue

            # --- 普通 CSP：jar + ext ---
            jar_ok = False
            jar_lat = FAIL_LAT
            if p["main_url"]:
                ok, jar_lat, reason = results.get(p["main_url"], (False, FAIL_LAT, "miss"))
                jar_ok = ok
                if not ok:
                    log_info(f"[CSP] jar 不可达[{reason}] key={key} jar={p['main_url']}")
            elif p["jar_fallback_ok"]:
                jar_ok = True
                log_warn(f"[CSP] key={key} jar 非 http，跳过连通性判定: {str(p['jar_raw']).strip()[:80]}")
            additional["jar_latency"] = jar_lat if jar_ok and jar_lat < FAIL_LAT else None

            if not jar_ok:
                log_warn(f"CSP jar 不可达，剔除 key={key} jar={p['main_url']}")
                drop_main += 1
                continue
            if not ext_ok and ext_n:
                log_warn(f"⚠CSP ext 不可达，保留并降级 key={key} ext={ext_raw}")
                ext_degraded += 1

            additional.setdefault("probe_kind", "csp")
            additional["net_reachable"] = True
            additional["probe_layers"] = {"network": "ok"}
            item.latency = max(jar_lat if jar_ok and jar_lat < FAIL_LAT else 0.0,
                               ext_lat if (ext_n and ext_ok) else 0.0)
            result.append(item)

        result.sort(key=lambda x: getattr(x, "latency", FAIL_LAT))
        log_info(f"CSP 探测完成：输入={total} 存活={len(result)} 剔除={total - len(result)}"
                 f"（主链接不可达={drop_main} ext降级={ext_degraded}）"
                 f"耗时={time.perf_counter() - t0:.1f}s {self.prober.stats_line()}")
        return result
