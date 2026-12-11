"""
tvbox.json 完整订阅源导出器，基于export.json多任务导出
每个任务独立执行：类型过滤 → class过滤 → demo过滤 → probe_level剔除 → 别名&类型标记 → 去av + 分类涉黄拆分 → 切片 → 模板合并输出
"""
import json
from pathlib import Path
from typing import Dict, Any, List
from script.service.export.base_exporter import BaseExporter
from script.service.export.exporter_helper import (
    load_template,
    safe_slice,
    filter_out_av_cms,
    rewrite_gh_temp_keys,
    load_demo_keywords,
    filter_by_demo_keywords,
    load_export_tasks,
    filter_by_site_type,
    load_alias_map,
    apply_alias_and_tag,
    apply_normal_categories,
    filter_by_video_quality,
    rewrite_to_local_path,
    write_local_refs_report,
)
from script.utils import merge_template_array
from script.utils.dedup_identity import dedupe_models, summary_lines
from script.utils.log_helper import log_debug, log_error, log_info, log_warn
from script.utils.parse_flags import (
    normalize_flags, normalize_parse_ext, parse_url_client_compatible, platform_flags,
)
from script.model.extra_model import ads_item_list_to_str, flags_item_list_to_str
from script.model.site_model import CspSite, CmsSite
from script.model.export_task_model import ExportTaskItem
from script.service.probe import asset_index, js_flavor


def _parse_rank(item) -> float:
    """导出时的解析器优先级（与 ParseProbe.run 的排序口径保持一致）。

    alive < verified_single < gated_login < unverified < gated_key < blocked。
    gated_login 提前是因为客户端带 Cookie/登录态仍可能可用；gated_key 要靠上游
    换 key，本轮基本不可用，放在未验证之后。
    """
    add = getattr(item, "additional", None) or {}
    if not isinstance(add, dict):
        add = {}
    status = str(add.get("parse_status") or "")
    reason = str(add.get("parse_error") or "")
    if status == "gated":
        return 1.5 if reason == "gated_login" else 3.5
    if status == "unverified" and reason == "region_blocked":
        # 跨轮确认"这台机器在该平台打不开"：保留但排在普通 unverified 之后，
        # 避免 parses_num 截断时把还没测明白的解析器先切掉。
        return 2.6
    return {"alive": 0.0, "verified_single": 1.0, "unverified": 2.0,
            "blocked": 4.0}.get(status, 5.0)


def _sort_parses_by_probe(parses):
    """按探测状态稳定排序，保证 parses_num 截断时先切掉最没价值的解析器。"""
    try:
        return sorted(list(parses or []), key=_parse_rank)
    except Exception:
        return list(parses or [])


def _probe_kind_of(site) -> str:
    """统一推断站点探针类型：优先读 additional["probe_kind"]，缺失时按 api/jar 形态兜底。"""
    add = getattr(site, "additional", None) or {}
    kind = add.get("probe_kind")
    if kind:
        return str(kind)
    api = (getattr(site, "api", "") or "").strip().lower()
    if api.endswith(".py"):
        return "py"
    if api.endswith(".js"):
        return "js"
    if api.startswith("csp_"):
        return "jar"
    return "csp"


def filter_by_probe_level(csp_list: List[CspSite], min_probe_level: int,
                          allow_partial: bool = False) -> List[CspSite]:
    """
    按统一计分（score.py：U*100+B*10）剔除不达标的运行时站点。

    规则：
    - 参与过滤的类型：py / js / jar / cms / t4（有运行时或可判定的）
    - 不参与的类型：csp / live / parse（只有连通性，没有五步链路）
    - min_probe_level <= 0 → 不过滤
    - probe_level 缺失（探针没跑 / 被 skip）→ 放行并记录 debug，绝不因为"没测"而删站
    - 低于阈值 → 剔除；allow_partial=True 时，probe_tier=partial
      （detail/play 已实测通过、search 明确未测）可越过阈值放行
    - 逐站记录走 debug，任务级汇总走 info
    """
    out = []
    filtered_kinds = ("py", "js", "jar", "cms", "t4")
    for site in csp_list:
        if min_probe_level <= 0:
            out.append(site)
            continue
        kind = _probe_kind_of(site)
        if kind not in filtered_kinds:
            out.append(site)
            continue
        additional = getattr(site, "additional", None) or {}
        if "probe_level" not in additional:
            log_debug(
                f"导出放行（未探测，无 probe_level）key={site.key} kind={kind} "
                f"status={additional.get('probe_status')}"
            )
            out.append(site)
            continue
        real_level = additional.get("probe_level") or 0
        if real_level < min_probe_level:
            tier = str(additional.get("probe_tier") or "").strip().lower()
            if allow_partial and tier == "partial":
                log_info(
                    f"导出放行（partial）key={site.key} kind={kind} name={site.name} "
                    f"probe_level={real_level} < 阈值={min_probe_level} "
                    f"sig={(additional.get('probe_bits') or {}).get('sig')}"
                )
                out.append(site)
                continue
            log_debug(
                f"导出剔除 key={site.key} kind={kind} name={site.name} "
                f"probe_level={real_level} < 阈值={min_probe_level} "
                f"tier={tier or '-'} "
                f"sig={(additional.get('probe_bits') or {}).get('sig')}"
            )
            continue
        out.append(site)
    return out


# js 驱动类型判定按文件路径缓存：同一驱动被上百站点共用，逐站读文件没必要
_FLAVOR_CACHE: Dict[str, dict] = {}


def _flavor_of(site) -> dict:
    add = getattr(site, "additional", None) or {}
    # 只认新版标记（带 syntax）：老缓存里只有 flavor，缺类型判定，必须重判
    if add.get("probe_js_flavor") and add.get("probe_js_syntax"):
        flavor = js_flavor.normalize_flavor(add.get("probe_js_flavor"))
        spider = add.get("probe_catvod_js_spider")
        if spider is None:
            spider = {"catvod_abi": True, "drpy": False}.get(flavor)
        return {
            "flavor": flavor,
            "variant": add.get("probe_js_variant", ""),
            "syntax": add.get("probe_js_syntax", ""),
            "catvod_js_spider": spider,
            "compat": flavor,
        }
    path = add.get("js_path") or add.get("js_cache") or ""
    if path and path in _FLAVOR_CACHE:
        return _FLAVOR_CACHE[path]
    got = js_flavor.classify_site(site)
    if path:
        _FLAVOR_CACHE[path] = got
    return got


def filter_by_catvod_js_spider(csp_list: List[CspSite], only_compat: bool = True) -> List[CspSite]:
    """按 js 爬虫类型过滤：catvod ABI spider 与 drpy 两类。

    - only_compat=True（默认）：js 源里只留 catvod ABI spider（`catvod_js_spider=True`）；
      drpy 模板源（经典版与 ESM 版都算）全部剔除；
      判不出类型（None）的放行并单独计数——宁可多留，也不因判不出就删站。
    - only_compat=False：js 源全部放行（全量/调试档）。
    非 js 源（py/jar/cms/t4/live/parse）不受影响。
    """
    if not only_compat:
        return list(csp_list)
    out: List[CspSite] = []
    dropped_drpy = kept_catvod = kept_unknown = 0
    for site in csp_list:
        if _probe_kind_of(site) != "js":
            out.append(site)
            continue
        got = _flavor_of(site)
        spider = got.get("catvod_js_spider")
        if spider is False:
            dropped_drpy += 1
            log_debug(f"导出剔除（drpy 模板源）key={site.key} name={site.name} "
                      f"variant={got.get('variant')} syntax={got.get('syntax')}")
            continue
        out.append(site)
        if spider is None:
            kept_unknown += 1
        else:
            kept_catvod += 1
    log_info(f"CatVodJsSpider=true 过滤：剔除 drpy {dropped_drpy}，"
             f"保留 catvod ABI {kept_catvod}，类型未知放行 {kept_unknown}")
    return out


def _parse_status(item) -> str:
    add = getattr(item, "additional", None) or {}
    return str(add.get("parse_status") or "").lower()


def _parse_platform_status(item) -> Dict[str, str]:
    add = getattr(item, "additional", None) or {}
    raw = add.get("parse_platform_status")
    return raw if isinstance(raw, dict) else {}


def prepare_export_parses(parses):
    """解析器导出门槛（第五十四批）。

    - 只导出本轮验证出流的解析器（alive / verified_single）；unverified/blocked/gated
      不再"凑数"进订阅，改由 `output/report/parses_audit.md` 审计；
    - ext.flag 归一化成客户端可识别的标准 token（中文别名/重复/带空格项会被收敛）；
    - 客户端按 `url=` 拼接，`?v=` / `?vurl=` 这类参数名对不上的接口直接剔除。
    """
    from collections import Counter
    kept = []
    stats = Counter()
    for item in list(parses or []):
        status = _parse_status(item)
        if status and status not in ("alive", "verified_single"):
            stats[status or "unknown"] += 1
            continue
        if not parse_url_client_compatible(getattr(item, "url", "")):
            stats["url_incompatible"] += 1
            log_debug(f"解析器导出剔除（客户端参数不兼容）: {getattr(item, 'name', '')} "
                      f"{getattr(item, 'url', '')}")
            continue
        item.ext = normalize_parse_ext(getattr(item, "ext", None))
        if status:
            stats[status] += 1
        else:
            stats["unknown_allowed"] += 1
        kept.append(item)
    total = len(list(parses or []))
    log_info(f"解析器导出门槛：输入 {total} 条，可用 {len(kept)} 条"
             f"（alive={stats.get('alive', 0)} verified_single={stats.get('verified_single', 0)}，"
             f"未验证/其他 {sum(v for k, v in stats.items() if k not in ('alive', 'verified_single', 'unknown_allowed'))}，"
             f"参数不兼容 {stats.get('url_incompatible', 0)}）")
    return kept


def filter_parses_by_platform(parses, platform: str):
    """只保留"在该平台真的出流"的解析器（parse_platform_status[platform]=ok）。"""
    platform = str(platform or "").strip().lower()
    if not platform:
        return list(parses or [])
    kept = []
    for item in list(parses or []):
        pmap = _parse_platform_status(item)
        if str(pmap.get(platform) or "").lower() == "ok":
            kept.append(item)
    return kept


class TvBoxExporter(BaseExporter):
    def export(self, data: Dict[str, Any], output_dir: str) -> None:
        """
        :param data: {
            "csp":[CspSite], "cms":[CmsSite], "parses":[...], "lives":[...], "ads":[...], "rules":[...], "doh":[...], "flags":[...],
            "setting":{"export_json_path":"xxx", "config_dir":"xxx", "alias_txt_path":"xxx"}
        }
        """
        setting = data.get("setting", {})
        export_json_path = setting.get("export_json_path", "")
        config_dir = setting.get("config_dir", "")
        alias_txt_path = setting.get("alias_txt_path", "")
        task_list: List[ExportTaskItem] = load_export_tasks(export_json_path, config_dir)
        if not task_list:
            log_info("TvBoxExporter: export.json不存在或者无导出任务，跳过")
            return

        raw_csp: List[CspSite] = data.get("csp", [])
        raw_cms: List[CmsSite] = data.get("cms", [])
        raw_parses = prepare_export_parses(_sort_parses_by_probe(data.get("parses", [])))
        raw_lives = data.get("lives", [])
        raw_ads = data.get("ads", [])
        raw_rules = data.get("rules", [])
        raw_doh = data.get("doh", [])
        raw_flags = data.get("flags", [])

        # 全局读取别名映射，所有导出任务共用一份alias配置
        alias_config = load_alias_map(alias_txt_path)
        # [other] av_category_keywords：正常订阅里要把这些涉黄分类名从 categories 剔掉
        av_keywords = setting.get("av_category_keywords") or None
        # [other] alias_add_type_suffix：改名时是否追加 [jar]/[py]/... 类型后缀
        add_suffix = bool(setting.get("alias_add_type_suffix", True))
        # [other] rewrite_local_path：三档模式 false / relative / url；默认 false
        rewrite_mode = str(setting.get("rewrite_local_path") or "false").strip().lower()
        if rewrite_mode in ("true", "1", "yes", "on"):
            rewrite_mode = "relative"
        if rewrite_mode not in ("relative", "url"):
            rewrite_mode = "false"
        rewrite_base_url = str(setting.get("rewrite_base_url") or "").strip().rstrip("/")
        # [other] asset_gc_rounds：未引用资源回收轮数（内容去重恒定开启）
        try:
            asset_gc_rounds = int(setting.get("asset_gc_rounds", 2) or 0)
        except (TypeError, ValueError):
            asset_gc_rounds = 2
        report_rows: List[dict] = []
        if rewrite_mode != "false":
            log_info(f"TvBoxExporter:本地路径改写模式={rewrite_mode}"
                     f"{'，base_url=' + rewrite_base_url if rewrite_mode == 'url' else ''}")
        if alias_config:
            log_info(f"TvBoxExporter:加载alias别名配置，共{len(alias_config)}条别名规则，"
                     f"类型后缀={'开' if add_suffix else '关'}")
        else:
            log_info("TvBoxExporter:未找到alias.txt（或无有效规则），跳过别名替换与类型后缀（站点名原样保留）")

        sub_dir = Path(output_dir) / "tvbox"
        sub_dir.mkdir(parents=True, exist_ok=True)

        for task in task_list:
            log_info(f"==== TvBoxExporter 开始生成文件: {task.FileName} ====")
            try:
                tpl = load_template(task.TemplateFile, config_dir)
            except (FileNotFoundError, ValueError) as exc:
                log_error(f"任务[{task.FileName}] 模板加载失败，跳过该任务: {exc}")
                continue
            if task.TemplateFile:
                log_info(f"任务[{task.FileName}] 使用指定模板: {task.TemplateFile}")
            else:
                log_info(f"任务[{task.FileName}] 未指定模板，使用默认 template.json")
            # 每个任务使用原始全量数据副本，互不干扰
            work_csp = raw_csp.copy()
            work_cms = raw_cms.copy()

            # ① SiteType 站点类型过滤
            work_csp, work_cms = filter_by_site_type(work_csp, work_cms, task.SiteType)

            # ② SiteClass 分类白名单过滤
            if task.SiteClass:
                work_csp = [s for s in work_csp if getattr(s, "site_class", None) in task.SiteClass]
                work_cms = [s for s in work_cms if getattr(s, "site_class", None) in task.SiteClass]

            # ③ DemoFile关键词过滤
            demo_full_path = ""
            if task.DemoFile:
                demo_full_path = Path(config_dir) / task.DemoFile
                demo_keys = load_demo_keywords(str(demo_full_path))
                if demo_keys:
                    log_info(f"任务[{task.FileName}] 使用DemoFile={task.DemoFile},关键词数:{len(demo_keys)}")
                    work_csp = filter_by_demo_keywords(work_csp, demo_keys)
                    work_cms = filter_by_demo_keywords(work_cms, demo_keys)

            # ==========④按统一计分 probe_level 剔除不达标站点（csp 脚本源 + cms 接口源）==========
            if task.probe_level:
                csp_before, cms_before = len(work_csp), len(work_cms)
                work_csp = filter_by_probe_level(work_csp, task.probe_level, task.allow_partial)
                work_cms = filter_by_probe_level(work_cms, task.probe_level, task.allow_partial)
                log_info(
                    f"任务[{task.FileName}] probe_level>={task.probe_level} 过滤："
                    f"csp {csp_before}->{len(work_csp)}（剔除 {csp_before - len(work_csp)}），"
                    f"cms {cms_before}->{len(work_cms)}（剔除 {cms_before - len(work_cms)}）"
                )

            # ④″ 爬虫类型分级：默认只导出 catvod ABI spider（剔除 drpy 模板源）；
            #     CatVodJsSpider=false 时导出全部 js 源
            only_catvod = True if task.CatVodJsSpider is None else bool(task.CatVodJsSpider)
            if only_catvod:
                before = len(work_csp)
                work_csp = filter_by_catvod_js_spider(work_csp, True)
                if before != len(work_csp):
                    log_info(f"任务[{task.FileName}] CatVodJsSpider=true 过滤："
                             f"csp {before}->{len(work_csp)}（剔除 {before - len(work_csp)}）")

            # ④′ 第三层过滤：视频测速按速度阈值剔除；only_4k 只留实测 4K；only_4k_label 只留标记为 4K 但未实测达标的站
            if task.speed_min_kbps or task.only_4k or task.only_4k_label:
                work_csp = filter_by_video_quality(
                    work_csp, task.speed_min_kbps, task.only_4k, task.only_4k_label)
                work_cms = filter_by_video_quality(
                    work_cms, task.speed_min_kbps, task.only_4k, task.only_4k_label)

            # ⑤别名替换 + 追加站点类型后缀标记（本任务 Rename=false 则完全不改名；
            #    alias 缺失同样不改名，后缀由 [other] 开关控制）
            if task.Rename:
                if alias_config or add_suffix:
                    work_csp = apply_alias_and_tag(work_csp, alias_config, add_suffix)
                    work_cms = apply_alias_and_tag(work_cms, alias_config, add_suffix)
            else:
                log_info(f"任务[{task.FileName}] Rename=false：跳过别名替换与类型后缀")

            # ⑤′ 本地路径改写：把 jar/api/ext 的网络地址改写成本地引用
            #    必须放在改名之后，导出 JSON 里才是最终路径；只改本轮真下载到本地的站点
            #    订阅文件可能落在子目录（FileName 带路径），相对基准必须取它自身的目录
            task_dir = (sub_dir / task.FileName).parent
            if rewrite_mode != "false":
                work_csp, stat = rewrite_to_local_path(
                    work_csp, str(task_dir), rewrite_mode, rewrite_base_url)
                if any(stat.values()):
                    log_info(f"任务[{task.FileName}] 本地引用：jar {stat['jar']} / "
                             f"api {stat['api']} / ext {stat['ext']} 个，"
                             f"校验拒绝 {stat.get('rejected', 0)} 个，"
                             f"回退上游URL {stat['fallback']} 个")
                report_rows.append({
                    "task": task.FileName, "mode": rewrite_mode, **stat,
                })

            # ⑥ cms剔除av站点（is_av=True：域名/文本命中），并给剩余正常站点补 categories
            #    —— 涉黄分类名从 categories 里剔掉，只写剩余正常分类名
            work_cms = filter_out_av_cms(work_cms)
            if work_cms:
                work_cms = apply_normal_categories(work_cms, av_keywords)

            # ⑦ 数量切片；值=0直接清空；None不限制
            #    切片之前先按内容身份去重，避免同一源（不同 key）重复占额度
            if work_csp or work_cms:
                combined = dedupe_models(
                    list(work_csp) + list(work_cms), prefer="best", track=False)
                work_csp = [s for s in combined if isinstance(s, CspSite)]
                work_cms = [s for s in combined if isinstance(s, CmsSite)]

            if task.sites_csp_num == 0:
                work_csp = []
            elif task.sites_csp_num is not None:
                work_csp = safe_slice(work_csp, task.sites_csp_num)

            if task.sites_cms_num == 0:
                work_cms = []
            elif task.sites_cms_num is not None:
                work_cms = safe_slice(work_cms, task.sites_cms_num)

            rewrite_gh_temp_keys(work_cms)

            # parses
            task_parses = raw_parses
            if task.ParsePlatform:
                task_parses = filter_parses_by_platform(task_parses, task.ParsePlatform)
                log_info(f"任务[{task.FileName}] 平台解析器过滤 {task.ParsePlatform}："
                         f"{len(raw_parses)} → {len(task_parses)}")
                if not task_parses:
                    log_info(f"任务[{task.FileName}] 没有 {task.ParsePlatform} 平台验证通过的解析器，"
                             f"该文件只含模板骨架（详见 output/report/parses_audit.md 平台维度）")
            if task.parses_num == 0:
                work_parses = []
            elif task.parses_num is not None:
                work_parses = safe_slice(task_parses, task.parses_num)
            else:
                work_parses = list(task_parses)

            # lives
            if task.lives_num == 0:
                work_lives = []
            elif task.lives_num is not None:
                work_lives = safe_slice(raw_lives, task.lives_num)
            else:
                work_lives = raw_lives.copy()

            log_info(f"任务[{task.FileName}] csp={len(work_csp)} cms={len(work_cms)} parses={len(work_parses)} lives={len(work_lives)}")

            site_objs = [i.to_dict() for i in work_csp] + [i.to_dict() for i in work_cms]
            tpl["sites"] = merge_template_array(tpl.get("sites", []), site_objs,
                                               kind="sites", unique_key=True)
            # 解析器：本任务产出的可用解析器排在前面，模板里的手工解析器放队尾
            # （模板里的 QQTV 系列是腾讯专用，长期占队首会让客户端先试错）。
            parse_base = [] if task.ParsePlatform else list(tpl.get("parses", []))
            tpl["parses"] = merge_template_array(
                parse_base, [i.to_dict() for i in work_parses],
                kind="parses", result_first=True)
            tpl["lives"] = merge_template_array(
                tpl.get("lives", []), [i.to_dict() for i in work_lives], kind="lives")
            tpl["ads"] = merge_template_array(
                tpl.get("ads", []), ads_item_list_to_str(raw_ads), kind="ads")
            flags_raw = flags_item_list_to_str(raw_flags)
            # flags 数组同样归一化：中文别名/带空格异体/重复项会让客户端平台匹配失败
            flags_clean = []
            seen_flag = set()
            for value in flags_raw:
                for token in normalize_flags(value):
                    if token not in seen_flag:
                        seen_flag.add(token)
                        flags_clean.append(token)
            tpl_flags = list(dict.fromkeys(normalize_flags(tpl.get("flags", []))))
            tpl["flags"] = merge_template_array(tpl_flags, flags_clean, kind="flags")
            tpl["rules"] = merge_template_array(
                tpl.get("rules", []), [i.to_dict() for i in raw_rules], kind="rules")
            tpl["doh"] = merge_template_array(
                tpl.get("doh", []), [i.to_dict() for i in raw_doh], kind="doh")

            out_file = sub_dir / task.FileName
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump(tpl, f, ensure_ascii=False, indent=2)
            log_info(f"✅生成完成: {out_file.absolute()}")

        # ⑦ 校验报告：本地引用总数 / 回退上游 URL 数 / 内容去重收益
        dedup_sum = None
        try:
            # 只有改写开启时 JSON 才引用本地文件；rewrite=false 时导出全是上游 URL，
            # 这时候回收会把所有本地资源判成"未引用"，必须跳过。
            if rewrite_mode != "false" and asset_gc_rounds > 0:
                asset_index.gc(output_root=str(Path(output_dir).absolute()),
                               rounds=asset_gc_rounds)
            dedup_sum = asset_index.stats()
            if dedup_sum:
                log_info(f"内容去重：唯一文件 {dedup_sum['unique']} 个，"
                         f"多站共享 {dedup_sum['shared']} 个，"
                         f"合计引用 {dedup_sum['refs']} 次，"
                         f"节省约 {dedup_sum['saved_bytes'] / 1048576:.1f} MB")
        except Exception as e:  # noqa: BLE001 - 去重统计失败不影响导出
            log_warn(f"内容去重统计失败（忽略）: {e}")
        if report_rows:
            rp = write_local_refs_report(
                str(Path(output_dir) / "report" / "local_refs.md"), report_rows,
                dedup_sum=dedup_sum)
            if rp:
                log_info(f"本地引用校验报告: {rp}")

        lines = summary_lines()
        if lines:
            log_info("集合身份去重统计：" + "；".join(lines))
