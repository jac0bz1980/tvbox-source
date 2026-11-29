from dataclasses import dataclass, field
from typing import Optional, Dict, Any


@dataclass
class CspSite:
    # ---------------------- TVBox JSON标准输出字段 to_dict输出 ----------------------
    key: str
    api: str
    jar: str
    type: int
    name: Optional[str] = None
    ext: Optional[str | Dict[str, Any]] = None
    playerType: Optional[int] = None
    searchable: Optional[int] = None
    quickSearch: Optional[int] = None
    filterable: Optional[int] = None
    changeable: Optional[int] = None
    # ---------------------- 程序内部运行状态，不输出JSON，存放additional ----------------------
    additional: Dict[str, Any] = field(default_factory=dict)

    @property
    def latency(self) -> float:
        return self.additional.get("latency", 0.0)

    @latency.setter
    def latency(self, val: float):
        self.additional["latency"] = val

    @property
    def sort_group(self) -> int:
        return self.additional.get("sort_group", 0)

    @sort_group.setter
    def sort_group(self, val: int):
        self.additional["sort_group"] = val

    # ========== 新增 site_class 属性 ==========
    @property
    def site_class(self) -> Optional[str]:
        return self.additional.get("site_class")

    @site_class.setter
    def site_class(self, val: Optional[str]):
        self.additional["site_class"] = val

    def to_dict(self) -> Dict[str, Any]:
        """严格输出TVBox sites标准json；additional内部状态全部丢弃"""
        d = {
            "key": self.key,
            "api": self.api,
            "jar": self.jar,
            "type": self.type,
            "name": self.name,
            "ext": self.ext,
            "playerType": self.playerType,
            "searchable": self.searchable,
            "quickSearch": self.quickSearch,
            "filterable": self.filterable,
            "changeable": self.changeable,
        }
        # 过滤掉值为None的key，输出json不携带null字段，贴合原版行为
        return {k: v for k, v in d.items() if v is not None}


@dataclass
class CmsSite:
    # ---------------------- TVBox JSON标准输出字段 to_dict输出 ----------------------
    key: str
    api: str
    type: int
    name: Optional[str] = None
    ext: Optional[Dict[str, Any]] = None
    playerType: Optional[int] = None
    searchable: Optional[int] = None
    quickSearch: Optional[int] = None
    filterable: Optional[int] = None
    changeable: Optional[int] = None
    # ---------------------- 程序内部运行状态，不输出JSON ----------------------
    additional: Dict[str, Any] = field(default_factory=dict)

    # _real_host 属于内部业务标记，不属于tvbox标准输出，放入additional
    @property
    def _real_host(self) -> Optional[str]:
        return self.additional.get("_real_host")

    @_real_host.setter
    def _real_host(self, val: Optional[str]):
        self.additional["_real_host"] = val

    @property
    def speed_val(self) -> float:
        return self.additional.get("speed_val", 0.0)

    @speed_val.setter
    def speed_val(self, val: float):
        self.additional["speed_val"] = val

    @property
    def latency(self) -> float:
        return self.additional.get("latency", 999.0)

    @latency.setter
    def latency(self, val: float):
        self.additional["latency"] = val

    @property
    def is_av(self) -> bool:
        return self.additional.get("is_av", False)

    @is_av.setter
    def is_av(self, val: bool):
        self.additional["is_av"] = val

    # ========== 新增 site_class 属性 ==========
    @property
    def site_class(self) -> Optional[str]:
        return self.additional.get("site_class")

    @site_class.setter
    def site_class(self, val: Optional[str]):
        self.additional["site_class"] = val

    def to_dict(self) -> Dict[str, Any]:
        """严格输出TVBox sites标准json；内部additional全部丢弃

        唯一例外：AvExporter 会给涉黄站点写 additional["categories"]，
        此时额外输出 "categories": [...] 字段（普通站点不受影响）。
        """
        d = {
            "key": self.key,
            "api": self.api,
            "type": self.type,
            "name": self.name,
            "ext": self.ext,
            "playerType": self.playerType,
            "searchable": self.searchable,
            "quickSearch": self.quickSearch,
            "filterable": self.filterable,
            "changeable": self.changeable,
        }
        categories = (self.additional or {}).get("categories")
        if categories:
            d["categories"] = list(categories)
        return {k: v for k, v in d.items() if v is not None}
