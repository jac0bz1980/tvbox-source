from abc import ABC, abstractmethod
from typing import List, Any


class BaseCrawler(ABC):
    """爬虫抽象基类，统一爬虫入口"""

    @abstractmethod
    def crawl(self) -> List[Any]:
        """
        执行爬取，返回站点对象列表
        """
        pass
