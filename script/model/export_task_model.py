from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class ExportTaskItem:
    """export.json 单条导出任务配置"""
    FileName: str
    SiteType: List[str] = field(default_factory=list)
    SiteClass: List[str] = field(default_factory=list)
    DemoFile: str = ""
    sites_csp_num: Optional[int] = None
    sites_cms_num: Optional[int] = None
    parses_num: Optional[int] = None
    lives_num: Optional[int] = None
    probe_level: Optional[int] = None
    # 是否允许 probe_tier=partial 的站点越过 probe_level 阈值：
    # partial = detail/play 已实测通过，search 明确未测（如 searchable=0）。
    # 默认 false，严格档行为不变。
    allow_partial: bool = False
    # 指定模板文件（相对 config 目录或绝对路径）；空=用默认 template.json
    TemplateFile: str = ""
    # 导出过滤（可选）：speed_min_kbps 按实测吞吐（KB/s）删站；only_4k=True 只导出实测 4K 站点
    # only_4k_label=True 只导出「线路名带 4K 标记但实测未达 width>=3000」的站点（4k_status=label_only）
    speed_min_kbps: Optional[float] = None
    only_4k: Optional[bool] = None
    only_4k_label: Optional[bool] = None
    # 解析器平台过滤（可选）：如 "qiyi" / "youku" / "qq"。
    # 设置后本任务只导出 parse_platform_status[该平台]=ok 的解析器，
    # 且不合并模板里的手工解析器（模板条目通常是别的平台专用）。
    ParsePlatform: str = ""
    # 是否按 alias.txt 重命名站点 name（本任务独立开关，默认 false 不改名）
    # false/未写 = 本文件完全不改名（既不按别名替换，也不追加 [jar]/[py]... 后缀）
    Rename: bool = False
    # CatVod JS Spider 开关（js 源类型过滤）：
    #   true（默认）= 只导出 catvod ABI spider 类型的 js 源（class extends Spider /
    #                 globalThis.spider / 函数对象 export default {init,home,...}）；
    #                 drpy 模板源（经典版与 ESM 版都算）剔除
    #   false       = 导出全部类型的 js 爬虫源（含 drpy、含 ESM）
    # 非 js 源（py/jar/cms/t4/live/parse）不受本开关影响；判定不出的 js 源按未知放行。
    CatVodJsSpider: Optional[bool] = True
