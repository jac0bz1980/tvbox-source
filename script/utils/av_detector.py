"""
utils/av_detector.py —— 涉黄内容检测纯函数
从原 filter/av_filter.py 抽出，不发起任何网络请求、不持有状态。
由 CmsProbe 在抓取 CMS list 接口时复用 resp_raw_text 调用，避免与 filter 阶段重复请求。

检测逻辑（任意命中即为涉黄）：
1. api 域名匹配 adult_domains 黑名单关键词
2. list 接口返回原始文本匹配 adult_keywords 关键词
"""
from urllib.parse import urlparse
from typing import Tuple


# 涉黄关键词列表
ADULT_KEYWORDS = [
    # 中文色情词汇
    '色情', '主播', '勾引', '野战', '偷拍', '内射', '骚穴', '口交', '自慰',
    '高潮', '喷水', '人妻', '淫乱', '调教', '沦陷', '巨乳', '熟女', '母狗',
    '啪啪', '约炮', '裸聊', '成人', '性爱', '做爱', '淫荡', '骚货', '欠操',
    '黑客破解', '网盘泄密', '私密', '偷窥', '偷欢', '色诱', '勾搭',
    '出轨', '乱伦', '性奴', '捆绑', '虐恋', '车震', '勾引',
    '麻豆', '杏吧', '色猫', '色南国', '黄AV', '老色逼', '淫水机',
    '香奶儿', '美少女', '番号', '白嫖', '精品', '91md', '性奴', '母狗',
    '处女', '破处', '开苞', '嫩模', '网红', '福利姬', 'cosplay',
    '无码', '有码', '中出', '颜射', '吞精', '足交', '乳交', '肛交',
    '双飞', '3P', '群P', '捆绑', '调教', '制服', '丝袜',
    '熟女', '少妇', '人妻', '萝莉', '御姐', '女王', '奴隶',
    '强奸', '迷奸', '偷拍', '盗摄', '露出', '野外', '公共',
    '色狼', '色魔', '偷窥狂', '暴露狂', '淫妇', '荡妇',
    '奶子', '屁股', '鸡巴', '阴茎', '阴道', '子宫', '精液',
    # 英文色情词汇
    'sex', 'porn', 'adult', 'erotic', 'xxx', 'jav',
    'hotgirl', 'webcam', 'nude', 'leaked', 'onlyfans',
    'fuck', 'pussy', 'dick', 'cock', 'boobs', 'tits',
    'orgasm', 'cum', 'creampie', 'anal', 'blowjob', 'handjob',
    'milf', 'teen', 'bdsm', 'bondage', 'slave', 'master',
    # 日语番号模式字符串
    'VENX-', 'Kin8tengoku',
    '金8天国', '金髪天国',
    # 特定标识
    '18禁', 'R18', '限制级', '成人向',
]

# 涉黄域名黑名单（子串匹配）
ADULT_DOMAINS = [
    '91md', 'fhapi9', 'shayuapi', 'lbapi9', 'jkunzyapi',
    'naixxzy', 'ddapi', 'maozy', 'sexnguon', 'xingba',
    'heimuer', 'apilj', 'gdlsp', 'xrbsp', 'kxgav',
    'msnii', 'pgxdy', 'jingpinx', 'xrbsp',
]


def check_domain_blacklist(api_url: str) -> Tuple[bool, str]:
    """检测 api 域名是否命中黑名单子串。"""
    if not api_url or not api_url.startswith(("http://", "https://")):
        return False, "api为空或者非http链接"
    try:
        host = urlparse(api_url).netloc.lower()
    except Exception:
        return False, "api url解析失败"
    for kw in ADULT_DOMAINS:
        if kw.lower() in host:
            return True, f"域名黑名单命中关键词: {kw}, host={host}"
    return False, "域名未命中黑名单"


def check_text_keywords(raw_text: str) -> Tuple[bool, str]:
    """检测文本是否命中涉黄关键词。"""
    if not raw_text or not isinstance(raw_text, str):
        return False, "待检测文本为空"
    lower_text = raw_text.lower()
    for kw in ADULT_KEYWORDS:
        if kw.lower() in lower_text:
            return True, f"内容关键词命中: {kw}"
    return False, "文本未命中关键词"


def detect_av(api_url: str, raw_text: str) -> Tuple[bool, str]:
    """
    综合判定是否涉黄。返回 (is_av, hit_msg)。
    任意一条命中即为涉黄；不发起网络请求。
    """
    domain_hit, domain_msg = check_domain_blacklist(api_url)
    if domain_hit:
        return True, domain_msg
    text_hit, text_msg = check_text_keywords(raw_text)
    if text_hit:
        return True, text_msg
    return False, ""


# ---------------------------------------------------------------- 分类级涉黄判定

# 常见涉黄 CMS 分类名关键词（cms list 接口 class/type_name 里出现即命中）
# 可在 config.ini [other] av_category_keywords 覆盖
DEFAULT_AV_CATEGORY_KEYWORDS = [
    "伦理", "伦理片", "韩国伦理", "日本伦理", "西方伦理", "港台伦理",
    "三级", "三级片", "情色", "涩涩", "色片", "激情", "午夜",
    "福利", "福利片", "福利姬", "私房", "大尺度", "写真", "写真热舞",
    "擦边", "擦边短剧", "无码", "有码", "成人片", "成人在线", "里番",
]


def match_av_categories(
    category_names: list,
    keywords: list | None = None,
) -> list:
    """在站点分类名列表里找涉黄分类。

    命中规则：分类名（小写）包含任一关键词（小写）即命中。
    返回命中的分类名列表（保留站点原始写法、按原顺序去重）；无命中返回空列表。
    """
    kw_list = [str(k).strip().lower() for k in (keywords or DEFAULT_AV_CATEGORY_KEYWORDS) if str(k).strip()]
    if not kw_list or not category_names:
        return []
    hits: list = []
    seen = set()
    for name in category_names:
        if not isinstance(name, str) or not name.strip():
            continue
        low = name.strip().lower()
        if low in seen:
            continue
        for kw in kw_list:
            if kw in low:
                seen.add(low)
                hits.append(name.strip())
                break
    return hits
