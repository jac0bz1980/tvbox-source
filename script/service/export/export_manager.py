from typing import List, Dict, Any
from script.service.export.base_exporter import BaseExporter
from script.utils.log_helper import log_info


class ExportManager:
    """导出管理器：注册多个导出器，依次批量执行导出"""
    def __init__(self):
        self.exporters: List[BaseExporter] = []

    def register(self, exporter: BaseExporter):
        """注册导出器，按注册顺序执行"""
        self.exporters.append(exporter)

    def run(self, data: Dict[str, Any], output_dir: str):
        """
        批量执行全部导出任务
        :param data: {"csp": [...], "cms": [...], "parse": [...]}
        :param output_dir: 输出目录
        """
        log_info("===== 开始执行全部导出任务 =====")
        for exp in self.exporters:
            exp.export(data, output_dir)
        log_info("===== 全部文件导出完成 =====")
