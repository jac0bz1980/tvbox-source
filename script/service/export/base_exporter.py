from abc import ABC, abstractmethod
from typing import Dict, Any


class BaseExporter(ABC):
    """导出器抽象基类，统一导出接口"""

    @abstractmethod
    def export(self, data: Dict[str, Any], output_dir: str) -> None:
        """
        执行导出
        :param data: 全部站点数据 {"csp":[...], "cms":[...], "parse":[...]}
        :param output_dir: 输出文件夹路径
        """
        pass
