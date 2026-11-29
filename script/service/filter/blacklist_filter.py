from typing import List, Any
from script.service.filter.base_filter import BaseFilter
from script.utils.log_helper import log_warn

class BlacklistFilter(BaseFilter):
    def __init__(self, black_set: List[str]):
        # 预转小写，避免循环里重复转换
        self.black_set = [bw.lower() for bw in black_set]
        self.check_fields = ["key", "jar", "name", "api", "url", "ext"]

    def filter(self, item_list: List[Any]) -> List[Any]:
        out = []
        for item in item_list:
            item_dict = item.to_dict()
            if not isinstance(item_dict, dict):
                out.append(item)
                continue
            hit = False
            hit_word = ""
            for bw in self.black_set:
                for fd in self.check_fields:
                    val = item_dict.get(fd)
                    if val is None or not isinstance(val, str):
                        continue
                    if bw in val.lower():
                        hit = True
                        hit_word = bw
                        break
                if hit:
                    break
            if hit:
                key_val = item_dict.get("key", "")
                log_warn(f"🗑黑名单过滤命中 key={key_val} keyword={hit_word}")
                continue
            out.append(item)
        return out

