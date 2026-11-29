from abc import ABC, abstractmethod
from typing import List, Any


class BaseProbe(ABC):
    """探针抽象基类：输入输出均为模型实例列表。"""

    @abstractmethod
    def run(self, item_list: List[Any]) -> List[Any]:
        raise NotImplementedError("子类必须实现 run 方法")
