"""解析器（parses）黑名单过滤器。

和站点黑名单同一个文件 config/blacklist.txt，同一套“字段值包含关键词即剔除”的语义，
但作为独立 Filter 在爬取完成后、ParseProbe 探测前执行。

parses 只比对 name、url，不比对 ext。
"""
from typing import List

from script.model.parse_model import ParseItem
from script.service.filter.base_filter import BaseFilter
from script.utils.log_helper import log_warn


class ParseBlacklistFilter(BaseFilter):
    def __init__(self, black_set: List[str]):
        self.black_set = [str(w).strip().lower() for w in (black_set or [])
                          if str(w).strip()]
        self.check_fields = ("name", "url")

    def _hit_word(self, item: ParseItem) -> str:
        if not self.black_set:
            return ""
        for word in self.black_set:
            for field in self.check_fields:
                value = getattr(item, field, None)
                if isinstance(value, str) and word in value.lower():
                    return word
        return ""

    def filter(self, item_list: List[ParseItem]) -> List[ParseItem]:
        if not self.black_set:
            return item_list
        out: List[ParseItem] = []
        for item in item_list:
            hit_word = self._hit_word(item)
            if hit_word:
                log_warn(f"🗑解析器黑名单过滤命中 name={item.name or ''} keyword={hit_word}")
                continue
            out.append(item)
        return out
