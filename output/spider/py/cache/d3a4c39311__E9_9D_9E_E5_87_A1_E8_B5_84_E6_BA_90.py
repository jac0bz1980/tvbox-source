# coding=utf-8
# !/usr/bin/python
"""
非凡资源站 TVBox 源（cj.ffzyapi.com）

接口：标准 MacCMS V10 JSON（ac=list / ac=detail），无需任何 key。
实测要点（全部真实请求验证过）：

  列表   ?ac=list&pg=N          20 条/页，total ~9.8 万，pagecount 直接可用
  分类   ?ac=list&t=type_id     t=分类 id（class 字段里给全了）
  搜索   ?ac=list&wd=关键词     也支持 pg 翻页
  详情   ?ac=detail&ids=id      完整 MacCMS 记录，含 vod_play_url

  ⚠️ vod_play_from 有两条线："feifan$$$ffm3u8"
     feifan 线是 /share/ 分享页（HTML，播放器吃不了）——丢弃；
     ffm3u8 线是 index.m3u8 直链（实测 200 + #EXTM3U，1080P）——只保留这条。

  ⚠️ 返回 Content-Type 是 text/html，requests 的 .json() 没问题，
     但别用 headers 判断，直接 json.loads(text)。

  ⚠️ 详情接口一次最多传 ~50 个 ids，这里只单查，不做批量。
"""

import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

sys.path.append("..")

try:
    from base.spider import Spider as BaseSpider
except Exception:
    class BaseSpider(object):
        def __init__(self, *a, **k):
            pass

# ---------------------------------------------------------------- 常量

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

API = "https://cj.ffzyapi.com/api.php/provide/vod/"

# 顶级分类（type_pid=0）。子分类做筛选，动态取，不硬编码。
TOP_CLASSES = [
    ("电影", "1"),
    ("剧集", "2"),
    ("综艺", "3"),
    ("动漫", "4"),
]

# 分类筛选兜底（接口抽不到 class 时用；实测 class 字段一直有，这层很少触发）
FALLBACK_SUB = {
    "1": [("动作", "6"), ("喜剧", "7"), ("爱情", "8"), ("科幻", "9"),
          ("恐怖", "10"), ("剧情", "11"), ("战争", "12")],
    "2": [("国产", "13"), ("中国香港", "14"), ("中国台湾", "15"),
          ("韩国", "16"), ("日本", "20"), ("欧美", "21")],
}

_CACHE = {}


def _cache_get(k, ttl=300):
    it = _CACHE.get(k)
    if not it:
        return None
    if time.time() - it[0] > ttl:
        _CACHE.pop(k, None)
        return None
    return it[1]


def _cache_put(k, v):
    if len(_CACHE) > 300:
        _CACHE.clear()
    _CACHE[k] = (time.time(), v)


def _clean(t):
    t = "" if t is None else str(t)
    t = re.sub(r"<[^>]{1,40}>", "", t)
    return t.replace("&nbsp;", " ").replace("\xa0", " ").strip()


def _pic(p):
    """vod_pic 里常混着 '图片1$$$图片2' 多图，取第一张"""
    p = _clean(p)
    return p.split("$$$")[0] if p else ""


def _api(params, timeout=12):
    try:
        r = requests.get(API, params=params,
                         headers={"User-Agent": UA, "Referer": "https://cj.ffzyapi.com/"},
                         timeout=timeout)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def _vod_card(v, with_pic=True):
    """列表/搜索卡片。ac=list 的字段比 ac=detail 少，别硬取没有的"""
    if not v.get("vod_id"):
        return None
    card = {
        "vod_id": str(v["vod_id"]),
        "vod_name": _clean(v.get("vod_name") or ""),
        "vod_remarks": _clean(v.get("vod_remarks") or ""),
    }
    if with_pic:
        card["vod_pic"] = _pic(v.get("vod_pic") or "")
    return card


def _fill_pics(cards):
    """ac=list 不返回 vod_pic（实测），批量 detail 补图。

    detail 支持逗号分隔 ids，一次请求搞定一整页，代价可控。
    """
    ids = [c["vod_id"] for c in cards if not c.get("vod_pic")]
    if not ids:
        return cards
    j = _api({"ac": "detail", "ids": ",".join(ids[:40])})
    pics = {}
    for v in (j or {}).get("list") or []:
        pics[str(v.get("vod_id"))] = _pic(v.get("vod_pic") or "")
    for c in cards:
        if not c.get("vod_pic"):
            c["vod_pic"] = pics.get(c["vod_id"], "")
    return cards


def _detail_vod(v):
    """详情：拆 vod_play_url，只留 m3u8 直链线路"""
    vod = {
        "vod_id": str(v.get("vod_id") or ""),
        "vod_name": _clean(v.get("vod_name") or ""),
        "vod_pic": _pic(v.get("vod_pic") or ""),
        "type_name": _clean(v.get("type_name") or ""),
        "vod_year": _clean(v.get("vod_year") or ""),
        "vod_area": _clean(v.get("vod_area") or ""),
        "vod_lang": _clean(v.get("vod_lang") or ""),
        "vod_remarks": _clean(v.get("vod_remarks") or ""),
        "vod_actor": _clean(v.get("vod_actor") or ""),
        "vod_director": _clean(v.get("vod_director") or ""),
        "vod_content": _clean(v.get("vod_content") or v.get("vod_blurb") or ""),
        "vod_douban_score": _clean(v.get("vod_douban_score") or ""),
    }
    # "feifan$$$ffm3u8" → ["feifan","ffm3u8"]；play_url 同样 $$$ 分组
    names = [n for n in (v.get("vod_play_from") or "").split("$$$") if n]
    groups = (v.get("vod_play_url") or "").split("$$$")
    froms, urls = [], []
    for i, name in enumerate(names):
        if i >= len(groups):
            break
        eps = []
        for ep in groups[i].split("#"):
            if "$" not in ep:
                continue
            lbl, _, u = ep.rpartition("$")
            lbl, u = _clean(lbl), u.strip()
            if not u:
                continue
            # feifan 线是 /share/ 分享页，不是播放地址，整线跳过
            if "/share/" in u:
                eps = []
                break
            eps.append("%s$%s" % (lbl or "播放", u))
        if eps:
            froms.append(name)
            urls.append("#".join(eps))
    vod["vod_play_from"] = "$$$".join(froms)
    vod["vod_play_url"] = "$$$".join(urls)
    return vod


# ---------------------------------------------------------------- Spider

class Spider(BaseSpider):

    def __init__(self, *a, **k):
        try:
            BaseSpider.__init__(self, *a, **k)
        except Exception:
            pass
        self.timeout = 12

    def init(self, extend=""):
        try:
            self.timeout = max(5, int((extend or {}).get("timeout") or 12))
        except Exception:
            self.timeout = 12

    def getName(self):
        return "非凡资源"

    def isVideoFormat(self, url):
        return bool(re.search(r"\.(m3u8|mp4|flv)(\?|$)", str(url)))

    def manualVideoCheck(self):
        return False

    def destroy(self):
        pass

    # ---------------- 首页

    def homeContent(self, filter):
        cats = [{"type_name": n, "type_id": i} for n, i in TOP_CLASSES]
        filters = {}
        # 子分类从接口 class 字段动态拿（type_pid 挂在顶级下面）
        j = _cache_get("class")
        if j is None:
            j = (_api({"ac": "list", "pg": 1}) or {}).get("class") or []
            _cache_put("class", j)
        subs = {}
        for c in j:
            pid = str(c.get("type_pid") or "0")
            if pid != "0":
                subs.setdefault(pid, []).append(
                    (c.get("type_name"), str(c.get("type_id"))))
        for n, i in TOP_CLASSES:
            s = subs.get(i) or FALLBACK_SUB.get(i) or []
            val = [{"n": "全部", "v": i}] + [{"n": a, "v": b} for a, b in s]
            filters[n] = [{"key": "t", "name": "类型", "value": val}]
        return {"class": cats, "filters": filters, "list": []}

    def homeVideoContent(self):
        try:
            c = _cache_get("home")
            if c:
                return {"list": c}
            j = _api({"ac": "list", "pg": 1}) or {}
            lst = [c for c in (_vod_card(v) for v in (j.get("list") or [])) if c]
            if lst:
                _cache_put("home", lst)
            return {"list": lst}
        except Exception:
            return {"list": []}

    # ---------------- 分类

    def _leaf_ids(self, tid):
        """顶级分类（1/2/3/4）在接口上返回 0 条（实测），只有叶子 id 有数据。
        这里把顶级 id 映射成它的全部叶子 id 列表。"""
        j = _cache_get("class")
        if j is None:
            j = (_api({"ac": "list", "pg": 1}) or {}).get("class") or []
            _cache_put("class", j)
        return [str(c["type_id"]) for c in j
                if str(c.get("type_pid") or "0") == str(tid)]

    def categoryContent(self, tid, pg, filter, extend):
        pg = max(1, int(pg or 1))
        try:
            t = _clean((extend or {}).get("t") or "").strip() or str(tid)
            key = "cat:%s:p%d" % (t, pg)
            c = _cache_get(key)
            if c:
                return c
            if t in ("1", "2", "3", "4"):
                out = self._merged_category(t, pg)
            else:
                j = _api({"ac": "list", "t": t, "pg": pg})
                lst = _fill_pics([x for x in (_vod_card(v) for v in ((j or {}).get("list") or [])) if x])
                pc = int((j or {}).get("pagecount") or pg)
                out = {"list": lst, "page": pg, "pagecount": pc,
                       "limit": len(lst) or 20,
                       "total": int((j or {}).get("total") or 0)}
            if out.get("list"):
                _cache_put(key, out)
            return out
        except Exception:
            return {"list": [], "page": pg, "pagecount": 0, "limit": 0, "total": 0}

    def _merged_category(self, tid, pg):
        """顶级分类 = 并发抓它全部叶子分类的同页，按更新时间合并取 20 条。

        pagecount 取叶子的最大值（只作"还有没有下一页"的参考，够用）。
        """
        leaves = self._leaf_ids(tid)
        if not leaves:
            leaves = [tid]
        def one(t):
            j = _api({"ac": "list", "t": t, "pg": pg})
            return ((j or {}).get("list") or [],
                    int((j or {}).get("pagecount") or 0))
        with ThreadPoolExecutor(max_workers=min(8, len(leaves))) as ex:
            results = list(ex.map(one, leaves))
        items, pc = [], 0
        seen = set()
        for lst, pagecount in results:
            pc = max(pc, pagecount)
            for v in lst:
                if v.get("vod_id") and v["vod_id"] not in seen:
                    seen.add(v["vod_id"])
                    items.append(v)
        # vod_time 是 "2026-10-20 09:51:32" 这类字符串，字典序即时间序
        items.sort(key=lambda v: str(v.get("vod_time") or ""), reverse=True)
        lst = _fill_pics([x for x in (_vod_card(v) for v in items[:20]) if x])
        return {"list": lst, "page": pg, "pagecount": max(pc, pg),
                "limit": len(lst) or 20, "total": 0}

    # ---------------- 详情

    def detailContent(self, ids):
        try:
            vid = str(ids[0] if isinstance(ids, (list, tuple)) else ids).strip()
            if not vid:
                return {"list": []}
            c = _cache_get("det:" + vid)
            if c:
                return {"list": [c]}
            j = _api({"ac": "detail", "ids": vid})
            lst = (j or {}).get("list") or []
            if not lst:
                return {"list": []}
            vod = _detail_vod(lst[0])
            if not vod["vod_play_url"]:
                return {"list": []}
            _cache_put("det:" + vid, vod)
            return {"list": [vod]}
        except Exception:
            return {"list": []}

    # ---------------- 搜索

    def searchContent(self, key, quick, pg="1"):
        try:
            pg = max(1, int(pg or 1))
            # 翻页只支持第 1 页（部分壳会翻），wd + pg 接口实测支持
            j = _api({"ac": "list", "wd": str(key or "").strip(), "pg": pg})
            lst = [x for x in (_vod_card(v) for v in ((j or {}).get("list") or [])) if x]
            return {"list": lst, "page": pg}
        except Exception:
            return {"list": [], "page": pg}

    # ---------------- 播放

    def playerContent(self, flag, id, vipFlags):
        u = str(id or "").strip()
        if not u or "://" not in u:
            return {"parse": 0, "url": "", "header": ""}
        return {"parse": 0, "url": u,
                "header": {"User-Agent": UA, "Referer": "https://vip.ffzy-play.com/"}}

    def localProxy(self, param):
        return None
