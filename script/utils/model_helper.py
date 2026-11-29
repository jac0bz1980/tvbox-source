import json

def merge_template_array(base_list: list, add_list: list) -> list:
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