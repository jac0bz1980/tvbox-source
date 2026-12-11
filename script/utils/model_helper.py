import json

from script.utils.dedup_identity import dedupe_dicts, ensure_unique_keys


def merge_template_array(base_list: list, add_list: list,
                         kind: str | None = None,
                         unique_key: bool = False,
                         result_first: bool = False) -> list:
    """模板数组与产出数组合并。

    - ``kind`` 为空时保留旧的"整条 JSON 完全相等"去重（用于纯字符串数组）；
    - 指定 ``kind``（sites/parses/lives/doh/rules/ads/flags）时按内容身份去重，
      模板条目优先（先出现者保留），避免同源不同 key 重复占额度；
    - ``result_first=True`` 时改为"产出条目优先、模板条目排到队尾"，用于 parses：
      模板里的手工解析器（如 QQTV 系列）常是单一平台专用，长期占队首会让客户端先试错；
    - ``unique_key=True`` 再对 sites 做 key 唯一性兜底，重复 key 自动改名
      ``key#2``，不再静默丢条目。
    """
    if kind:
        # 每个导出任务都会调用一次，这里不计入全局统计（否则 summary 会按任务数放大）
        left, right = (list(add_list or []), list(base_list or [])) \
            if result_first else (list(base_list or []), list(add_list or []))
        merged = dedupe_dicts(left + right, kind, track=False)
        if unique_key:
            merged = ensure_unique_keys(merged)
        return merged

    combined = []
    sig_set = set()
    for item in base_list:
        sig = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if sig not in sig_set:
            sig_set.add(sig)
            combined.append(item)
    for item in add_list:
        sig = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if sig not in sig_set:
            sig_set.add(sig)
            combined.append(item)
    return combined

def normalize_site_item(site:dict) -> dict:
    api = site.get("api","")
    if "spider" in site:
        site["jar"] = site.pop("spider")
    if "key" in site and isinstance(site["key"],str):
        site["key"] = site["key"].strip()
    if "api" in site and isinstance(site["api"],str):
        site["api"] = site["api"].rstrip()
    if api.startswith("csp"):
        if "jar" in site and isinstance(site["jar"],str):
            site["jar"] = site["jar"].strip()
            if site["jar"] == "":
                del site["jar"]
        if "ext" in site:
            ev = site["ext"]
            if isinstance(ev,str):
                ev = ev.strip()
                if ev == "":
                    del site["ext"]
    for k in ("playerType","searchable","quickSearch"):
        if k in site:
            try:
                site[k] = int(site[k])
            except (ValueError,TypeError):
                del site[k]
    del_keys = [k for k,v in site.items() if v is None]
    for k in del_keys:
        del site[k]
    return site

def normalize_live_item(live:dict) -> dict:
    if "key" in live and isinstance(live["key"],str):
        live["key"] = live["key"].strip()
    if "playerType" in live:
        try:
            live["playerType"] = int(live["playerType"])
        except (ValueError,TypeError):
            del live["playerType"]
    del_keys = [k for k,v in live.items() if v is None]
    for k in del_keys:
        del live[k]
    return live

def normalize_simple_dict(d:dict) -> dict:
    item = dict(d)
    del_keys = [k for k,v in item.items() if v is None]
    for k in del_keys:
        del item[k]
    return item