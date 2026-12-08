"""
service/export/exporter_helper.py —— 各导出器共享的公共逻辑（消除重复）
- load_template：模板 JSON 读取并模块级缓存，避免每个导出器重复读盘
- safe_slice / filter_out_av_cms / rewrite_gh_temp_keys：通用的切片、涉黄过滤、临时 key 重写
- apply_cms_categories / collect_av_categories：cms 分类字段的涉黄拆分（正常分类 vs 涉黄分类）
- load_demo_keywords / filter_by_demo_keywords：demo.txt关键词模糊筛选站点
"""
import copy
import hashlib
import json
import os
import re
from typing import Any, List, Set
from urllib.parse import urlparse
from script.config.config_loader import TEMPLATE_JSON
from script.config.settings import AppSettings
from script.model.export_task_model import ExportTaskItem
from script.utils.log_helper import log_warn

# WSL 形态路径 /mnt/e/xxx -> E:\xxx（缓存里的 js_path 可能是 WSL 下写进去的）
_WSL_PATH_RE = re.compile(r"^/mnt/([a-zA-Z])/(.+)$")

_template_cache: dict[tuple[str, int, int], dict] = {}


def load_template(template_file: str = "", config_dir: str = "") -> dict:
    """读取任务模板 JSON；template_file 为空时用默认 config/template.json。

    - 相对路径按 config_dir 解析，绝对路径直接使用；
    - 指定了模板但文件不存在时抛 FileNotFoundError，由导出器按任务跳过并报错；
    - 默认模板缺失时返回空 dict（保持原有兜底行为）；
    - 缓存 key 带文件 mtime/size，模板改过之后同一进程内重新调度也能读到新内容；
    - 每次返回深拷贝，避免多个任务/导出器互相污染。
    """
    raw_path = str(template_file or "").strip()
    use_default = not raw_path
    path = raw_path or TEMPLATE_JSON

    if not os.path.isabs(path):
        base = config_dir or os.path.dirname(TEMPLATE_JSON)
        path = os.path.abspath(os.path.join(base, path))
    else:
        path = os.path.abspath(path)

    if not os.path.isfile(path):
        if use_default:
            log_warn(f"默认模板不存在: {path}")
            return {}
        raise FileNotFoundError(f"指定模板不存在: {path}")

    try:
        st = os.stat(path)
        cache_key = (path, st.st_mtime_ns, st.st_size)
        if cache_key not in _template_cache:
            with open(path, "r", encoding="utf-8") as f:
                _template_cache[cache_key] = json.load(f)
        return copy.deepcopy(_template_cache[cache_key])
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"模板读取失败: {path}: {exc}") from exc


def safe_slice(items: List[Any], limit: int | None) -> List[Any]:
    """安全切片：limit 为 None 或 <=0 时返回原列表。"""
    if limit is None or limit < 0:
        return items
    return items[:limit]


def filter_out_av_cms(items: List[Any]) -> List[Any]:
    """剔除 additional["is_av"]=True 的涉黄 cms 站点（域名/文本命中），切片之前调用。

    注意：仅"分类名命中涉黄关键词"的站点不算 is_av（不打 is_av 标），它们会留在正常订阅里，
    只是把涉黄分类名从 categories 里剔掉，见 apply_cms_categories()。
    """
    return [x for x in items if not getattr(x, "additional", {}).get("is_av", False)]


def collect_av_categories(site: Any, keywords: List[str] | None = None) -> List[str]:
    """取站点的涉黄分类名：优先用 CmsProbe 已算出的 additional["av_categories"]，
    缺失时按关键词在 additional["cms_categories"] 里现算。"""
    add = getattr(site, "additional", None) or {}
    hit = add.get("av_categories")
    if hit:
        return list(hit)
    cats = add.get("cms_categories") or []
    if not cats:
        return []
    from script.utils.av_detector import match_av_categories
    return match_av_categories(cats, keywords)


def apply_cms_categories(site: Any, keywords: List[str] | None = None,
                         mode: str = "normal") -> Any:
    """给 cms 站点补 to_dict 输出用的 additional["categories"]，返回**副本**（不动原始对象）。

    mode="normal"：正常订阅用 → cms_categories 去掉涉黄分类后的剩余分类；
                   全被剔除时 **不写** categories 字段（宁可让客户端用站点自带的分类）。
    mode="av"    ：涉黄订阅用 → 只写命中的涉黄分类（av_categories）。
    """
    add = getattr(site, "additional", None) or {}
    cats = add.get("cms_categories") or []
    hit = collect_av_categories(site, keywords)

    s = copy.copy(site)
    s.additional = dict(add)
    chosen: List[str] = []
    if mode == "av":
        chosen = hit
    else:
        av_set = set(hit)
        chosen = [c for c in cats if c not in av_set]

    if chosen:
        s.additional["categories"] = chosen
    else:
        s.additional.pop("categories", None)
    return s


def apply_normal_categories(site_list: List[Any], keywords: List[str] | None = None) -> List[Any]:
    """批量给正常 cms 站点补 categories（剔除涉黄分类）。"""
    return [apply_cms_categories(s, keywords, "normal") for s in site_list]


def rewrite_gh_temp_keys(cms_items: List[Any]) -> None:
    """就地重写 key 以 gh_temp 开头的站点为随机动物 key/name。"""
    for sit in cms_items:
        old_key = getattr(sit, "key", "")
        if old_key.startswith("gh_temp"):
            from script.utils.name_helper import get_random_animal_name
            cn_name, py_key = get_random_animal_name()
            sit.key = py_key
            sit.name = cn_name


def load_demo_keywords(demo_txt_path: str) -> List[str]:
    """
    读取demo.txt关键词列表，**保留文件内先后顺序**
    #开头视为注释；空行跳过；全部转小写，用于后续不区分大小写模糊匹配
    :param demo_txt_path: settings.demo_txt_path 文件路径
    :return: 小写关键词list，文件不存在返回空list
    """
    keywords = []
    if not os.path.exists(demo_txt_path):
        return keywords
    with open(demo_txt_path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.strip()
            if not raw:
                continue
            if raw.startswith("#"):
                continue
            keywords.append(raw.lower())
    return keywords


def filter_by_demo_keywords(items: List[Any], keywords: List[str]) -> List[Any]:
    """
    根据demo关键词对站点name做模糊匹配筛选，输出按demo.txt关键词顺序排序
    - keywords为空：直接返回原列表，不做过滤
    - 站点name转小写，只要包含任意一个关键词即保留；
    - 排序规则：取该站点命中的【demo中最先出现的关键词】作为排序key；
    - 同一个关键词命中多条站点，维持原始列表中的相对先后顺序。
    :param items: CspSite / CmsSite 对象列表
    :param keywords: load_demo_keywords返回的【有序】小写关键词list
    :return: 过滤+排序后的站点列表
    """
    if not keywords:
        return items

    hit_list = []
    for orig_idx, site in enumerate(items):
        site_name = getattr(site, "name", "")
        name_low = site_name.lower()
        # 查找这个站点命中的【demo里最先出现】的关键词下标
        match_idx = None
        for kw_idx, kw in enumerate(keywords):
            if kw in name_low:
                match_idx = kw_idx
                break
        if match_idx is not None:
            # 保存：(demo关键词下标, 原始序列下标, 站点对象)
            hit_list.append((match_idx, orig_idx, site))

    # 先按demo关键词下标排序；同一个关键词(match_idx相同)，按原始列表orig_idx维持原有顺序
    hit_list.sort(key=lambda t: (t[0], t[1]))
    return [item[2] for item in hit_list]

def filter_by_video_quality(items: List[Any], speed_min_kbps: float | None = None,
                            only_4k: bool | None = None,
                            only_4k_label: bool | None = None) -> List[Any]:
    """按第三层标记过滤站点。

    - speed_min_kbps：只保留 speed_kbps >= 阈值 的站点（单位 KB/s）；
      有测速结论但失败（failed/no_url/sniff_failed/ffprobe_missing）的剔除；
      只有未测速（disabled/skipped）才放行，避免误删没测的站。
    - only_4k：只保留实测确认 4K 的站点（additional["is_4k"]=True，label_only 不算）；
    - only_4k_label：只保留「线路名带 4K 标记、但实测没达到 width>=3000」的站点
      （additional["4k_status"]=="label_only"），用于单独收集"可能 4K"的线路；
      与 only_4k 同时为真时取并集（实测 4K + label_only 都保留）。
    """
    if not speed_min_kbps and not only_4k and not only_4k_label:
        return items
    _PASS_NO_SPEED = ("disabled", "skipped", "no_media")
    _NON_MEASURABLE_KINDS = ("token", "cloud", "p2p", "parse")
    out: List[Any] = []
    for site in items:
        add = getattr(site, "additional", None) or {}
        if only_4k or only_4k_label:
            is_4k = bool(add.get("is_4k"))
            is_label = str(add.get("4k_status") or "") == "label_only"
            if only_4k and only_4k_label:
                if not (is_4k or is_label):
                    continue
            elif only_4k:
                if not is_4k:
                    continue
            elif not is_label:
                continue
        if speed_min_kbps:
            kbps = add.get("speed_kbps")
            status = str(add.get("speed_status") or "")
            kind = str(add.get("play_kind") or "")
            non_measurable = add.get("media_direct") is False or kind in _NON_MEASURABLE_KINDS
            if kbps is None:
                # 没测到速度 ≠ 不可用：非直连播放源（token/网盘/解析）按放行处理，不删站
                if status in _PASS_NO_SPEED or non_measurable or (
                        status == "sniff_failed" and kind == "html"):
                    log_warn(f"导出放行（未测速）key={getattr(site, 'key', '')} "
                             f"status={status} kind={kind or '-'}")
                else:
                    continue
            elif float(kbps) < float(speed_min_kbps):
                continue
        out.append(site)
    return out


def load_export_tasks(export_json_path: str, config_dir: str) -> List[ExportTaskItem]:
    """
    读取export.json导出任务配置
    :param export_json_path: settings.export_json_path 完整路径
    :param config_dir: config目录，用于拼接DemoFile完整路径
    :return: ExportTaskItem列表；文件不存在返回空列表
    """
    tasks: List[ExportTaskItem] = []
    if not os.path.exists(export_json_path):
        return tasks
    with open(export_json_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    export_arr = raw.get("export", [])
    for item in export_arr:
        task = ExportTaskItem(
            FileName=item.get("FileName", ""),
            SiteType=item.get("SiteType", []),
            SiteClass=item.get("SiteClass", []),
            DemoFile=item.get("DemoFile", ""),
            sites_csp_num=item.get("sites_csp_num"),
            sites_cms_num=item.get("sites_cms_num"),
            parses_num=item.get("parses_num"),
            lives_num=item.get("lives_num"),
            probe_level=item.get("probe_level"),
            allow_partial=bool(item.get("allow_partial", False)),
            TemplateFile=str(item.get("TemplateFile") or "").strip(),
            speed_min_kbps=item.get("speed_min_kbps"),
            only_4k=item.get("only_4k"),
            only_4k_label=item.get("only_4k_label"),
            Rename=False if item.get("Rename") is None else bool(item.get("Rename")),
            CatVodJsSpider=(None if item.get("CatVodJsSpider") is None
                            else bool(item.get("CatVodJsSpider"))),
        )
        if not task.FileName:
            continue
        tasks.append(task)
    return tasks

def filter_by_site_type(csp_list: List[Any], cms_list: List[Any], allow_types: List[str]):
    """
    SiteType过滤
    allow_types空列表：原样返回
    返回 (filtered_csp, filtered_cms)
    类型定义：
        cms → CmsSite
        jar → csp.jar非空
        py → csp.api.lower().endswith(".py")
        js → csp.api.lower().endswith(".js")
        t4 → csp.type ==4
    """
    if not allow_types:
        cms_clean = []
        empty_api = 0
        for s in cms_list:
            if getattr(s, "type", -1) != 4 and not str(getattr(s, "api", "") or "").strip():
                empty_api += 1
                continue
            cms_clean.append(s)
        if empty_api:
            log_warn(f"SiteType过滤：剔除 api 为空的 CMS 站点 {empty_api} 个")
        return csp_list.copy(), cms_clean
    out_csp = []
    for s in csp_list:
        jar_val = getattr(s, "jar", "") or ""
        jar_val = jar_val.strip()
        api = getattr(s, "api", "") or ""
        api_low = api.lower()
        st = getattr(s, "type", -1)
        hit = False
        if "jar" in allow_types and jar_val:
            hit = True
        if "py" in allow_types and api_low.endswith(".py"):
            hit = True
        if "js" in allow_types and api_low.endswith(".js"):
            hit = True
        if "t4" in allow_types and st == 4:
            hit = True
        if hit:
            out_csp.append(s)
    out_cms = []
    # cms 列表里也会混有 type=4 的 T4 直链站点：按类型归属，避免 "t4" 任务漏站、
    # "cms" 任务把直链站点当普通 CMS 导出
    want_cms = "cms" in allow_types
    want_t4 = "t4" in allow_types
    empty_api = 0
    for s in cms_list:
        st = getattr(s, "type", -1)
        # api 为空的 CMS 是无接口地址的坏站：无论阈值怎么配都不应该导出
        if st != 4 and not str(getattr(s, "api", "") or "").strip():
            empty_api += 1
            continue
        if st == 4:
            if want_t4:
                out_cms.append(s)
        elif want_cms:
            out_cms.append(s)
    if empty_api:
        log_warn(f"SiteType过滤：剔除 api 为空的 CMS 站点 {empty_api} 个")
    return out_csp, out_cms

def load_alias_map(alias_txt_path: str) -> List[tuple[str, List[str]]]:
    """
    读取alias.txt别名配置
    每行格式：新名称,匹配词1,匹配词2,...
    返回 [(new_name, [match_word_list]), ...]
    :param alias_txt_path: 文件完整路径
    :return: 列表；文件不存在返回空列表
    """
    alias_list = []
    if not os.path.exists(alias_txt_path):
        return alias_list
    with open(alias_txt_path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.strip()
            if not raw or raw.startswith("#"):
                continue
            parts = [p.strip() for p in raw.split(",")]
            if len(parts) < 2:
                continue
            new_name = parts[0]
            match_keys = parts[1:]
            alias_list.append((new_name, match_keys))
    return alias_list


def get_site_suffix_tag(site) -> str:
    """获取站点类型后缀标记 [jar]/[py]/[js]/[t4]/[cms]，优先级 jar > py > js > t4"""
    from script.model.site_model import CmsSite, CspSite
    if isinstance(site, CmsSite):
        # T4 直链站点可能在 cms 列表里（type=4），后缀优先判 t4
        return "t4" if getattr(site, "type", -1) == 4 else "cms"
    jar_val = getattr(site, "jar", "") or ""
    jar_val = jar_val.strip()
    api = getattr(site, "api", "") or ""
    api_low = api.lower()
    st = getattr(site, "type", -1)
    if jar_val:
        return "jar"
    if api_low.endswith(".py"):
        return "py"
    if api_low.endswith(".js"):
        return "js"
    if st == 4:
        return "t4"
    return ""


def apply_alias_and_tag(site_list: List[Any], alias_cfg: List[tuple[str, List[str]]],
                        add_suffix: bool = True) -> List[Any]:
    """
    应用别名替换 + （可选）追加类型后缀标记；返回新对象列表，不修改原model实例

    - alias_cfg 为空（alias.txt 不存在/无有效行）→ **完全不改名**（不按别名替换、也不追加类型后缀），
      原样返回（仍复制对象，避免下游 to_dict 前的临时改动污染原始数据）
    - add_suffix=False（config.ini [other] alias_add_type_suffix=false）→ 只按 alias 改名，不加 [jar]/[py]...
      该开关只在 alias.txt 有有效规则时才起作用
    注意：不修改原对象，使用copy，只改变 to_dict 输出的 name；model 实例本身 name 保持不变，
    防止影响后续过滤逻辑
    """
    if not alias_cfg:
        return list(site_list)
    out = []
    for orig_site in site_list:
        # 浅拷贝足够：这里只改 name（标量字段），而 to_dict() 会丢弃 additional，
        # deepcopy 整个 additional（4K/测速/诊断大字段）是纯浪费（8 个导出任务 × 全量站点）。
        s = copy.copy(orig_site)
        orig_name = getattr(s, "name", "") or ""
        final_name = orig_name
        # 别名完全匹配（alias.txt 读不到时 alias_cfg 为空，这一步自然跳过 → 不改名）
        for new_name, match_words in (alias_cfg or []):
            if orig_name in match_words:
                final_name = new_name
                break
        if add_suffix:
            tag = get_site_suffix_tag(s)
            if tag:
                final_name = f"{final_name}[{tag}]"
        # 修改副本的name属性，原始model对象不受影响
        setattr(s, "name", final_name)
        out.append(s)
    return out


def _path_of_additional(site_additional: dict, kind: str) -> str:
    """从站点 additional 里取"已落盘文件路径"：kind=jar/js/py

    探测阶段就写好了（jar_path / js_path(+js_cache) / py_path），导出阶段只读不算。
    """
    if kind == "jar":
        p = str(site_additional.get("jar_path") or "")
        if p:
            return p
        # 兼容旧缓存：jar 落盘路径早期只写在 jar_check.final_path 里
        check = site_additional.get("jar_check") or {}
        return str(check.get("final_path") or "") if isinstance(check, dict) else ""
    if kind == "py":
        return str(site_additional.get("py_path") or "")
    if kind == "js":
        return str(site_additional.get("js_path") or site_additional.get("js_cache") or "")
    return ""


def _local_abs(path: str) -> str:
    """把 WSL 形态 (/mnt/e/...) 还原成 Windows 路径；其他原样返回。"""
    p = str(path or "").strip()
    m = _WSL_PATH_RE.match(p)
    if m:
        return f"{m.group(1).upper()}:\\" + m.group(2).replace("/", "\\")
    return p


def _rel_link(path: str, base_dir: str) -> str:
    """绝对本地路径 → 相对 base_dir 的 posix 风格相对路径；文件不存在返回空串。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    # 先用原样路径探一次（WSL 下 /mnt/e/... 本来就是可用的），再把 /mnt/x/ 还原成 X:\ 重试
    cand = [raw]
    alt = _local_abs(raw)
    if alt != raw:
        cand.append(alt)
    target = next((p for p in cand if os.path.isfile(p)), "")
    if not target:
        return ""
    try:
        rel = os.path.relpath(os.path.abspath(target), os.path.abspath(base_dir))
    except ValueError:
        return ""
    return rel.replace(os.sep, "/")


_MD5_CACHE: dict[tuple[str, int, float], str] = {}


def _md5_of(path: str) -> str:
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_size, st.st_mtime)
        hit = _MD5_CACHE.get(key)
        if hit is not None:
            return hit
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
        _MD5_CACHE[key] = digest
        return digest
    except OSError:
        return ""


def _jar_fallback(jar_url: str, base_dir: str) -> str:
    """旧缓存没有 jar_path 时，按文件名去 output/spider/jar 里认领已下载的 jar。"""
    name = os.path.basename(urlparse(str(jar_url or "")).path)
    if not name:
        return ""
    cand = os.path.join(os.path.dirname(os.path.abspath(base_dir)), "spider", "jar", name)
    return cand if os.path.isfile(cand) else ""


def _ext_link_map(site_additional: dict) -> dict:
    """ext 附属文件 url -> 本地路径（探测阶段 probe_ext / jar_ext 落的账）。"""
    mapping: dict[str, str] = {}
    for key in ("probe_ext", "jar_ext"):
        for it in (site_additional.get(key) or []):
            if isinstance(it, dict) and it.get("url") and it.get("path"):
                mapping[str(it["url"]).strip()] = str(it["path"])
    return mapping


def rewrite_to_local_path(site_list: List[Any], base_dir: str) -> tuple[List[Any], dict]:
    """把 jar / api / ext 指向的网络地址改写成本地缓存的相对路径（相对 base_dir）。

    - 时机：必须在改名（apply_alias_and_tag）之后调用，导出 JSON 里就是最终路径；
    - 数据来源：探测阶段下载落盘时写入 additional 的 jar_path / js_path / py_path /
      probe_ext[].path / jar_ext[].path，本地文件不存在则不改（保持原 URL，避免导出死链）；
    - jar：整串替换（原值可能是 "url;md5;xxx"，md5 段保留在改写后的路径后面）；
    - api：仅 js / py 脚本源的 api 是文件，其它（cms/t4 接口）不动；
    - ext：按 ext 里出现的链接逐个替换，未命中的片段原样保留。
    返回 (新列表, 计数)；浅拷贝站点对象，不改动原始 model。
    """
    stat = {"jar": 0, "api": 0, "ext": 0}
    out: List[Any] = []
    for orig in site_list:
        add = getattr(orig, "additional", None) or {}
        s = copy.copy(orig)
        # ---- jar ----
        jar_val = str(getattr(s, "jar", "") or "")
        if jar_val:
            url_part, sep, tail = jar_val.partition(";md5;")
            rel = _rel_link(_path_of_additional(add, "jar"), base_dir)
            if not rel:
                fb = _jar_fallback(url_part, base_dir)
                # 带 ;md5; 的 jar 必须校验一致，避免把同名不同域的旧文件指过去
                if fb and (not sep or not tail or _md5_of(fb) == tail.strip().lower()):
                    rel = _rel_link(fb, base_dir)
            if rel:
                setattr(s, "jar", f"{rel}{sep}{tail}" if sep else rel)
                stat["jar"] += 1
        # ---- api（只处理 js / py 脚本源）----
        api_val = str(getattr(s, "api", "") or "")
        if api_val:
            kind = str(add.get("probe_kind") or "")
            if kind not in ("js", "py"):
                low = api_val.lower()
                kind = "js" if ".js" in low else ("py" if ".py" in low else "")
            if kind in ("js", "py"):
                rel = _rel_link(_path_of_additional(add, kind), base_dir)
                if rel:
                    setattr(s, "api", rel)
                    stat["api"] += 1
        # ---- ext（附属规则/配置文件）----
        ext_val = getattr(s, "ext", None)
        if isinstance(ext_val, str) and ext_val.strip():
            mapping = _ext_link_map(add)
            new_ext = ext_val
            hit = 0
            for url, path in mapping.items():
                if url and url in new_ext:
                    rel = _rel_link(path, base_dir)
                    if rel:
                        new_ext = new_ext.replace(url, rel)
                        hit += 1
            if hit:
                setattr(s, "ext", new_ext)
                stat["ext"] += 1
        out.append(s)
    return out, stat
