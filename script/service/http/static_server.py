"""
简易静态http文件服务，根目录output，不修改全局os.chdir
用于访问导出的tvbox订阅json文件
⚠仅内网开发使用，禁止公网暴露
"""
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from typing import Any


class RootStaticHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, root: Path, **kwargs: Any):
        self.root = root.resolve()
        super().__init__(*args, **kwargs)

    def translate_path(self, path: str) -> str:
        # 重写路径翻译，安全拼接根目录，防止路径穿越
        # path来自http url，例如 "/tvbox/tvbox.json"
        rel = path.lstrip("/")
        target_path = (self.root / rel).resolve()
        # 安全校验，禁止跳出根目录（防路径遍历攻击）
        if not target_path.is_relative_to(self.root):
            return str(self.root)
        return str(target_path)


def run_static_http(host: str, port: int, root_dir: Path) -> None:
    """
    运行静态http服务（阻塞函数，放到后台daemon线程运行）
    """
    def handler_factory(*args: Any, **kwargs: Any):
        return RootStaticHandler(*args, root=root_dir, **kwargs)

    server = HTTPServer((host, port), handler_factory)
    print(f"[HTTP] 静态服务启动：http://{host}:{port} 根目录:{root_dir.absolute()}")
    print(f"示例访问：http://127.0.0.1:{port}/tvbox/tvbox.json")
    try:
        server.serve_forever()
    except Exception:
        print("[HTTP] http服务已终止")
