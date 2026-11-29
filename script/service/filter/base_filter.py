from abc import ABC, abstractmethod
from typing import List, Any


class BaseFilter(ABC):
    """过滤器抽象基类：输入输出均为模型实例列表。"""

    @abstractmethod
    def filter(self, item_list: List[Any]) -> List[Any]:
        raise NotImplementedError("filter 必须子类实现")
