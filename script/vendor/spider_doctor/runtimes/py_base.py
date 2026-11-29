"""base.spider 桩模块 —— py 源 `from base.spider import Spider` 的桌面替代。

FongMi 的真身是 chaquopy 注入的 base/spider.py（ABC 单例）。桌面环境下
chaquopy 桥（com.github.catvod.Proxy 等 import）不可用，此桩补齐：

- 同名 PascalCase 空方法签名（与 FongMi base/spider.py 一致）
- getDependence()/getName() 默认实现
- loadSpider/loadModule 钩子（源里可能用到）
"""

from __future__ import annotations

from abc import ABCMeta, abstractmethod
from importlib.machinery import SourceFileLoader


class Spider(metaclass=ABCMeta):
    """与 FongMi chaquo/src/main/python/base/spider.py 同签名的桌面桩。"""

    _instance = None

    def __init__(self):
        self.extend = ""

    def __new__(cls, *args, **kwargs):
        if cls._instance:
            return cls._instance
        cls._instance = super().__new__(cls)
        return cls._instance

    @abstractmethod
    def init(self, extend=""):
        pass

    def homeContent(self, filter):
        pass

    def homeVideoContent(self):
        pass

    def categoryContent(self, tid, pg, filter, extend):
        pass

    def detailContent(self, ids):
        pass

    def searchContent(self, key, quick, pg="1"):
        pass

    def playerContent(self, flag, id, vipFlags):
        pass

    def liveContent(self, url):
        pass

    def localProxy(self, param):
        pass

    def isVideoFormat(self, url):
        pass

    def manualVideoCheck(self):
        pass

    def action(self, action):
        pass

    def destroy(self):
        pass

    def getName(self):
        pass

    def getDependence(self):
        return []

    def loadSpider(self, name):
        return self.loadModule(name).Spider()

    def loadModule(self, name):
        import os

        base = os.path.dirname(os.path.abspath(self.__module__ and __file__))
        path = os.path.join(os.path.dirname(base), name + ".py")
        return SourceFileLoader(name, path).load_module()
