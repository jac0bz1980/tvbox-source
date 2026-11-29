from typing import List
from script.service.crawler.base_crawler import BaseCrawler
from script.utils.log_helper import log_info


class CrawlerManager:
    """爬虫管理器：注册多个爬虫，串行执行爬虫任务，收集结果"""
    def __init__(self):
        self.crawlers: List[BaseCrawler] = []

    def register(self, crawler: BaseCrawler):
        """注册爬虫实例，按注册顺序依次执行"""
        self.crawlers.append(crawler)

    def run_all(self) -> dict:
        """
        批量执行所有爬虫
        返回字典：key=爬虫标识，value=对应站点列表
        """
        output = {}
        log_info("===== 爬虫任务开始 =====")
        for crawler in self.crawlers:
            crawler_name = type(crawler).__name__
            log_info(f"👉 执行爬虫: {crawler_name}")
            site_list = crawler.crawl()
            output[crawler_name] = site_list
            log_info(f"✅ {crawler_name} 爬取完成，获取站点数：{len(site_list)}")
        log_info("===== 全部爬虫任务执行完毕 =====")
        return output
