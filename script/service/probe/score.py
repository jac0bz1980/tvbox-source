"""
script/service/probe/score.py

统一计分：五步两层位图（py / js / cms / jar 共用同一套口径）。

口径（用户定义）：
    detail + play + search 三者全通过 = 可用（能不能用）
    home + category 只影响浏览体验（好不好逛）

编码：
    U = detail<<2 | play<<1 | search      → 0..7   （可用层）
    B = home<<1   | category              → 0..3   （浏览层）
    probe_level = U*100 + B*10            → 0..730（步长 10）

可读性：
    百位 = 能不能用（7 最强），十位 = 好不好逛
    730=全通；700=首页分类都挂但详情+播放+搜索可用；630=缺搜索；0=死站

三值语义（v4）：
    ok / fail / nt。nt 表示"确实没测到"（searchable=0、配置关闭、前置未通过），
    不再等价于 fail：detail+play 已实测通过、search 为 nt 时，level 按 700 记，
    probe_tier 标记 partial（partial_reason=search_not_tested）。
    只有 search 明确 fail 才继续压到 630（partial_reason=search_failed），
    这样"没测到"与"测了不行"在数据上是两件事，不再靠 allow_partial 兜。

阈值（config/export.json 的 probe_level）：
    0   → 全收（full.json）
    700 → 严格可用（tvbox / clean / py）
    630 → 允许缺 search（js / tiny）
"""
from __future__ import annotations

from typing import Any, Dict

STEP_NAMES = ("home", "category", "detail", "play", "search")
USABLE_STEPS = ("detail", "play", "search")   # 可用层
BROWSE_STEPS = ("home", "category")           # 浏览层

# 三值状态
STATE_OK = "ok"
STATE_FAIL = "fail"
STATE_NT = "nt"     # 前置未通过/配置关闭，确实没测到

LEVEL_USABLE = 700
LEVEL_USABLE_NO_SEARCH = 630

# 播放地址形态：只有 direct / html 可能被 VideoProbe 实测；其余只是"源声称能播"
_PLAY_CLOUD_HOSTS = ("aliyundrive.com", "alipan.com", "pan.quark.cn", "drive.uc.cn",
                     "pan.baidu.com", "115.com", "cloud.189.cn", "123pan.com")
_PLAY_OFFICIAL_HOSTS = ("v.qq.com", "iqiyi.com", "youku.com", "mgtv.com", "bilibili.com",
                        "tv.sohu.com", "le.com", "pptv.com")


def classify_play_kind(url: Any) -> str:
    """direct / html / parse / cloud / p2p / stream / token；空串表示没有播放地址。"""
    import re
    u = str(url or "").strip()
    if not u:
        return ""
    low = u.lower()
    if low.startswith(("magnet:", "ed2k:", "thunder://", "ftp://")):
        return "p2p"
    if low.startswith(("rtmp://", "rtsp://", "rtp://", "udp://")):
        return "stream"
    if low.startswith(("json:", "parse:")) or "jx.php" in low or "/parse?url=" in low:
        return "parse"
    if any(h in low for h in _PLAY_CLOUD_HOSTS):
        return "cloud"
    if low.startswith(("http://", "https://")):
        if any(h in low for h in _PLAY_OFFICIAL_HOSTS):
            return "html"
        path = re.split(r"[?#]", low, maxsplit=1)[0]
        if path.endswith((".html", ".htm")):
            return "html"
        return "direct"
    return "token"


def kind_measurable(kind: str) -> bool:
    return kind in ("direct", "html")


def normalize_state(value: Any) -> str:
    """把各种写法归一成 ok / fail / nt。

    - True / "ok" / "pass" / "true"  → ok
    - False / "fail" / "error"       → fail
    - None / "skip" / "nt" / 缺省    → nt
    """
    if value is True:
        return STATE_OK
    if value is False:
        return STATE_FAIL
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("ok", "pass", "true", "yes", "1"):
            return STATE_OK
        if v in ("fail", "false", "no", "0", "error"):
            return STATE_FAIL
    return STATE_NT


def normalize_steps(steps: Any) -> Dict[str, str]:
    """steps 允许是 {name: bool|str} 或 SiteReport.steps 列表（含 level/ok/skipped）。"""
    out: Dict[str, str] = {}
    if isinstance(steps, dict):
        for name in STEP_NAMES:
            if name in steps:
                out[name] = normalize_state(steps.get(name))
        return out
    if isinstance(steps, (list, tuple)):
        for s in steps:
            if isinstance(s, dict):
                name = s.get("level")
                if name in STEP_NAMES:
                    if s.get("skipped"):
                        out[name] = STATE_NT
                    else:
                        out[name] = STATE_OK if s.get("ok") else STATE_FAIL
            else:
                name = getattr(s, "level", None)
                if name in STEP_NAMES:
                    if getattr(s, "skipped", None):
                        out[name] = STATE_NT
                    else:
                        out[name] = STATE_OK if getattr(s, "ok", False) else STATE_FAIL
    return out


def compute(steps: Any) -> Dict[str, Any]:
    """由五步状态算出 level / 位图 / 等级 / 可用性。

    三值口径（重要）：`nt`（确实没测到，如 searchable=0 / 配置关闭 / 前置未通过）
    不再等价于 `fail`。可用层里 detail/play 已实测通过的站点，search 为 nt 时按
    "已验证可用、搜索未证实"处理（level 记 700，probe_tier 记 partial）：
    这类站点在客户端是能用的，此前被压到 630 后必须靠 allow_partial 才导出。
    """
    st = normalize_steps(steps)
    b = {name: st.get(name) == STATE_OK for name in STEP_NAMES}

    u = (int(b["detail"]) << 2) | (int(b["play"]) << 1) | int(b["search"])
    # u_eff：nt 不降级（detail/play 已测时不再把搜索缺失算成缺陷）
    u_eff = u
    if b["detail"] and b["play"] and st.get("search") != STATE_FAIL:
        u_eff = (1 << 2) | (1 << 1) | 1
    bw = (int(b["home"]) << 1) | int(b["category"])
    level = u_eff * 100 + bw * 10
    if u_eff > u:
        # 搜索未实测（nt）而 detail/play 已通过：只补到 700 这一档，不再叠加 home/category
        # 的 10/20/30 分，避免"搜索没测"的站点分数反而高过完全 verified 的站点（730）。
        level = 700

    # 等级只是展示字段，判据一律用 level（避免"等级"与"分数"两套口径再次分叉）
    if u == 7:
        grade = "A"
    elif u >= 4:
        grade = "B"
    elif u >= 1:
        grade = "C"
    elif bw > 0:
        grade = "C"
    else:
        grade = "D"

    usable = u == 7
    degraded = usable and bw < 3

    # 三态结论（不改变 level 的既有含义）：
    #   verified  = detail/play/search 都实测通过
    #   partial   = detail/play 已验证，search 未证实（searchable=0 / 关闭搜索 /
    #               合法空列表 / 搜索报错）；这是“能看能播但搜索弱”，不是死源
    #   unverified= detail 已验证，但 play 未验证；不能当作可用源导出
    #   failed    = 可用层出现明确 fail，或 detail 未通过
    detail_ok = b["detail"]
    play_ok = b["play"]
    search_ok = b["search"]
    search_state = st.get("search")
    play_state = st.get("play")
    verified = usable
    partial = bool(detail_ok and play_ok and search_state in (STATE_NT, STATE_FAIL))
    partial_reason = ""
    if partial:
        partial_reason = "search_failed" if search_state == STATE_FAIL else "search_not_tested"
    unverified = bool(
        detail_ok and not verified and not partial
        and play_state in (STATE_OK, STATE_NT)
        and search_state in (STATE_OK, STATE_NT)
    )
    if verified:
        tier = "verified"
    elif partial:
        tier = "partial"
    elif unverified:
        tier = "unverified"
    else:
        tier = "failed"

    sig = (f"DPS:{int(b['detail'])}{int(b['play'])}{int(b['search'])} "
           f"HC:{int(b['home'])}{int(b['category'])}")
    return {
        "level": level,
        "u": u,
        "u_eff": u_eff,
        "b": bw,
        "grade": grade,
        "usable": usable,
        "verified": verified,
        "partial": partial,
        "partial_reason": partial_reason,
        "unverified": unverified,
        "tier": tier,
        "degraded": degraded,
        "sig": sig,
        "steps": st,
        "not_tested": [n for n in STEP_NAMES if st.get(n) == STATE_NT],
    }


def level_of(steps: Any) -> int:
    return compute(steps)["level"]


def grade_of(steps: Any) -> str:
    return compute(steps)["grade"]
