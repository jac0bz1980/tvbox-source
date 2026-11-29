"""jar 源（csp_）静态验证 v1 —— 桌面无 Android 运行时，做结构级验证并明确标注。"""

from __future__ import annotations

import hashlib
import re
import urllib.request
import zipfile
from io import BytesIO


class JarError(Exception):
    pass


def _fetch(url: str, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "okhttp/4.10.0"})  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


def resolve_jar(site_jar: str, config_jar: str) -> str | None:
    """站点级 jar 优先，回退配置全局 spider。md5;hash 后缀剥离。"""
    j = site_jar or config_jar or ""
    j = j.split(";md5;")[0].strip()
    return j or None


def static_check_jar(jar_url: str, class_name: str, timeout: float = 60.0) -> dict:
    """验证 jar 可取 + dex 内含目标 spider 类。返回报告 dict。

    class_name: csp_ 后的类名（如 csp_XYCharts → XYCharts）。
    timeout: 下载超时（秒）。
    """
    want = f"Lcom/github/catvod/spider/{class_name};"
    rep: dict = {"jar_url": jar_url, "class": class_name, "ok": False, "detail": "", "sha256": ""}
    try:
        if jar_url.startswith("http"):
            raw = _fetch(jar_url, timeout=timeout)
        else:
            with open(jar_url, "rb") as f:
                raw = f.read()
        rep["sha256"] = hashlib.sha256(raw).hexdigest()[:16]
        rep["size"] = len(raw)

        # jar/dex 容器探测：FongMi 的 spider jar 是 zip（内含 classes.dex）或直接 dex
        dex_bytes = raw
        if raw[:2] == b"PK":
            with zipfile.ZipFile(BytesIO(raw)) as zf:
                names = zf.namelist()
                rep["entries"] = len(names)
                dex_names = [n for n in names if n.endswith(".dex")]
                if not dex_names:
                    rep["detail"] = "zip 内无 .dex（不是 FongMi spider jar）"
                    return rep
                dex_bytes = b"".join(zf.read(n) for n in dex_names)
        elif raw[:3] not in (b"dex", b"de\x03"):
            rep["detail"] = f"非法魔数 {raw[:4]!r}"
            return rep

        if dex_bytes[:3] != b"dex":
            rep["detail"] = "dex 魔数缺失"
            return rep

        # dex 字符串表里搜类签名（免完整 dex 解析：字符串是 MUTF-8 明文可 grep）
        if want.encode() in dex_bytes:
            rep["ok"] = True
            rep["detail"] = f"类 {want} 存在于 dex 字符串表（静态验证，未真实运行）"
        else:
            # 宽松：列出实际包含的 spider 类供诊断
            found = sorted(set(re.findall(rb"Lcom/github/catvod/spider/([A-Za-z0-9_$]+);", dex_bytes)))[:20]
            rep["detail"] = f"目标类不存在；jar 内含: {[f.decode() for f in found]}"
        return rep
    except Exception as e:  # noqa: BLE001
        rep["detail"] = f"{type(e).__name__}: {e}"
        return rep
