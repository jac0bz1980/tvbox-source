from typing import List, Any
from script.service.filter.base_filter import BaseFilter


class FilterManager:
    """过滤器链管理器：注册多个过滤器，顺序批量执行"""
    def __init__(self):
        self.filters: List[BaseFilter] = []

    def register(self, filter_inst: BaseFilter):
        """注册过滤器，按注册顺序执行"""
        self.filters.append(filter_inst)

    def run(self, item_list: List[Any]) -> List[Any]:
        """按顺序执行全部过滤器链"""
        current = item_list
        for f in self.filters:
            current = f.filter(current)
            if len(current) == 0:
                break
        return current
