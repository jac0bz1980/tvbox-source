from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List, Union


@dataclass
class AdsItem:
    """
    tvbox顶层 ads 数组单条元素
    源格式: "ads": ["屏蔽词1","屏蔽词2"]
    """
    value: str
    additional: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Filter流水线统一返回dict，导出器取 .value 输出原始字符串"""
        d = {
            "value": self.value
        }
        d.update(self.additional)
        return d


@dataclass
class FlagsItem:
    """
    tvbox顶层 flags 数组单条元素
    源格式: "flags": ["标记A","标记B"]
    """
    value: str
    additional: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Filter流水线统一返回dict，导出器取 .value 输出原始字符串"""
        d = {
            "value": self.value
        }
        d.update(self.additional)
        return d

@dataclass
class RulesItem:
    """
    tvbox顶层 rules 请求/网页过滤规则
    官方规范：hosts / regex / script / exclude 均为字符串数组，兼容旧订阅字符串简写
    {
      "name": "bdys10净化",
      "hosts": ["bdys10.com"],
      "regex": ["/obj/"],
      "script": ["js代码"],
      "exclude": [".m3u8"]
    }
    """
    name: Optional[str] = None
    hosts: Optional[List[str]] = None
    regex: Optional[List[str]] = None
    script: Optional[List[str]] = None
    exclude: Optional[List[str]] = None
    additional: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "name": self.name,
            "hosts": self.hosts,
            "regex": self.regex,
            "script": self.script,
            "exclude": self.exclude
        }
        clean_base = {k: v for k, v in d.items() if v is not None}
        clean_base.update(self.additional)
        return clean_base


@dataclass
class DohItem:
    """
    tvbox顶层 doh DNS-over-https配置
    {
      "name":"阿里",
      "url":"https://dns.alidns.com/dns-query",
      "ips":["223.5.5.5","223.6.6.6","2400:3200::1"]
    }
    """
    name: Optional[str] = None
    url: Optional[str] = None
    ips: Optional[List[str]] = None
    additional: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "name": self.name,
            "url": self.url,
            "ips": self.ips
        }
        clean_base = {k: v for k, v in d.items() if v is not None}
        clean_base.update(self.additional)
        return clean_base

# =========工具函数：导出使用，提取value生成纯字符串数组========
def ads_item_list_to_str(items: List[AdsItem]) -> List[str]:
    return [x.value for x in items]

def flags_item_list_to_str(items: List[FlagsItem]) -> List[str]:
    return [x.value for x in items]
