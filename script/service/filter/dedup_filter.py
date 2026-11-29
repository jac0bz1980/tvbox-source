from typing import List, Any, Set, Optional, Tuple
import json
from script.service.filter.base_filter import BaseFilter
from script.model.site_model import CspSite, CmsSite
from script.model.live_model import LiveItem
from script.model.parse_model import ParseItem
from script.model.extra_model import AdsItem, RulesItem, FlagsItem, DohItem
from script.utils.log_helper import log_info


class DedupFilter(BaseFilter):
    """
    去重过滤器【修复版】
    - CspSite: key 作为签名
    - CmsSite: _real_host 作为签名
    - LiveItem、ParseItem: url 作为签名
    - AdsItem / FlagsItem: value 作为签名
    - DohItem: 组合签名 name+url+ips
    - RulesItem: 完整组合签名 name+hosts+regex+script+exclude+additional
    - 签名格式：类名#指纹串，避免不同模型签名冲突
    """
    def __init__(self):
        self.used_sig: Set[str] = set()

    @staticmethod
    def _list_to_tuple_safe(v: Optional[List]) -> Optional[Tuple]:
        """list安全转tuple，None保持None"""
        if v is None:
            return None
        return tuple(v)

    @staticmethod
    def _make_sign(item: Any) -> Optional[str]:
        """生成去重签名，返回 None 代表跳过不去重。"""
        cls_name = type(item).__name__

        if isinstance(item, CspSite):
            val = getattr(item, "key", "") or ""
            sig_body = val
        elif isinstance(item, CmsSite):
            val = getattr(item, "_real_host", "") or ""
            sig_body = val
        elif isinstance(item, (LiveItem, ParseItem)):
            val = getattr(item, "url", "") or ""
            sig_body = val
        elif isinstance(item, (AdsItem, FlagsItem)):
            val = getattr(item, "value", "") or ""
            sig_body = val
        elif isinstance(item, DohItem):
            # DohItem 组合: name + url + ips
            name = getattr(item, "name", None)
            url = getattr(item, "url", None)
            ips = DedupFilter._list_to_tuple_safe(getattr(item, "ips", None))
            fp_tuple = (name, url, ips)
            sig_body = json.dumps(fp_tuple, ensure_ascii=False, sort_keys=True)
        elif isinstance(item, RulesItem):
            # RulesItem 完整多字段组合指纹: name,hosts,regex,script,exclude,additional
            name = getattr(item, "name", None)
            hosts = DedupFilter._list_to_tuple_safe(getattr(item, "hosts", None))
            regex = DedupFilter._list_to_tuple_safe(getattr(item, "regex", None))
            script = DedupFilter._list_to_tuple_safe(getattr(item, "script", None))
            exclude = DedupFilter._list_to_tuple_safe(getattr(item, "exclude", None))
            addi = tuple(sorted(getattr(item, "additional", {}).items()))
            fp_tuple = (name, hosts, regex, script, exclude, addi)
            sig_body = json.dumps(fp_tuple, ensure_ascii=False, sort_keys=True)
        else:
            # 未知模型，不去重
            return None

        return f"{cls_name}#{sig_body}"

    def filter(self, item_list: List[Any]) -> List[Any]:
        result: List[Any] = []
        self.used_sig.clear()
        for item in item_list:
            sig = self._make_sign(item)
            if sig is None:
                result.append(item)
                continue
            if sig not in self.used_sig:
                self.used_sig.add(sig)
                result.append(item)
        log_info(f"DedupFilter: 原始{len(item_list)} -> 去重后{len(result)}")
        return result
