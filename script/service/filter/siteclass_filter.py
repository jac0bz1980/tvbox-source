from typing import List, Any, Dict, List as TypingList
import os
import re
from script.service.filter.base_filter import BaseFilter
from script.model.site_model import CspSite, CmsSite
from script.utils.log_helper import log_warn, log_info


class SiteClassFilter(BaseFilter):
    """站点分类过滤器 SiteClassFilter
    自定义解析siteclass.txt，语法：
        [分类名]  切换当前分类
        #开头整行是注释
        每行一个关键词
    比对字段：name / api / ext；ext支持str/dict，json序列化后匹配
    - 文件不存在 / 无有效规则：不按关键词分类，全部标为「未分类」
    - 命中关键词赋对应分类名；未命中统一标「未分类」
    """

    UNCLASSIFIED = "未分类"

    def __init__(self, siteclass_file_path: str):
        self._file_path = siteclass_file_path
        # key:分类名称, value:该分类下关键词列表(List[str])，全部小写
        self._class_rule_map: Dict[str, TypingList[str]] = {}
        self._load_rules()

    def _load_rules(self) -> None:
        """手写解析器，不再使用configparser"""
        fp = self._file_path
        if not os.path.exists(fp):
            log_warn(f"SiteClassFilter: siteclass文件不存在 {fp}，跳过分类打标")
            self._class_rule_map = {}
            return

        rule_map: Dict[str, TypingList[str]] = {}
        current_section: str | None = None
        # 匹配 [分类名]
        section_pat = re.compile(r"^\[(.*?)\]\s*$")
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        continue
                    # #整行注释
                    if line.startswith("#"):
                        continue
                    m = section_pat.match(line)
                    if m:
                        # 切换分类段
                        sec_name = m.group(1).strip()
                        current_section = sec_name
                        if sec_name not in rule_map:
                            rule_map[sec_name] = []
                        continue
                    # 普通关键词行，必须已经进入section
                    if current_section is not None:
                        kw = line.lower()
                        rule_map[current_section].append(kw)
        except Exception as e:
            log_warn(f"SiteClassFilter:读取文件异常 {fp}, err={e}，跳过分类打标")
            self._class_rule_map = {}
            return

        # 清理空分类
        final_map = {}
        for sec, kw_list in rule_map.items():
            clean_kw = [k for k in kw_list if k.strip()]
            if clean_kw:
                final_map[sec] = clean_kw
        self._class_rule_map = final_map

        if len(self._class_rule_map) > 0:
            log_info(f"SiteClassFilter:加载完成，分类数量:{len(self._class_rule_map)}，分类列表:{list(self._class_rule_map.keys())}")
        else:
            log_warn("SiteClassFilter: siteclass.txt内无有效分类规则，跳过分类打标")

    @staticmethod
    def _any_field_match(site_name: str, site_api: str, site_ext: Any, kw_list: TypingList[str]) -> bool:
        """
        多字段模糊包含匹配（不区分大小写）
        比对：name、api、ext；ext支持str/dict，会转为字符串
        任意一个字段命中任意关键词返回True
        """
        def to_low_str(val: Any) -> str:
            if val is None:
                return ""
            if isinstance(val, dict):
                import json
                return json.dumps(val, ensure_ascii=False).lower()
            return str(val).lower()

        name_low = to_low_str(site_name)
        api_low = to_low_str(site_api)
        ext_low = to_low_str(site_ext)

        for kw in kw_list:
            if kw in name_low or kw in api_low or kw in ext_low:
                return True
        return False

    def filter(self, item_list: List[Any]) -> List[Any]:
        result: List[Any] = []
        for item in item_list:
            if not isinstance(item, (CspSite, CmsSite)):
                result.append(item)
                continue

            site_name = getattr(item, "name", "") or ""
            site_api = getattr(item, "api", "") or ""
            site_ext = getattr(item, "ext", None)

            hit_cls = None
            for cls_name, kw_list in self._class_rule_map.items():
                if self._any_field_match(site_name, site_api, site_ext, kw_list):
                    hit_cls = cls_name
                    break  # 命中第一个分类即停止

            # 命中 → 写分类名；未命中 → 统一标「未分类」（导出时可被 SiteClass 白名单显式选中）
            item.site_class = hit_cls if hit_cls is not None else self.UNCLASSIFIED
            result.append(item)
        if not self._class_rule_map:
            log_warn(f"SiteClassFilter: 无有效分类规则，全部站点标记为「{self.UNCLASSIFIED}」")
        return result
