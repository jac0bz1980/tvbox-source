"""配置加载：TVBox/FongMi 订阅解析 + 2423 加密解密。

2423 格式（与 tvbox-manager crypto.py 同源）：
  "2423" + hex(key) + "2324" + CT_HEX + hex(iv13)
  iv13 = urandom(6).hex() + "0"（13 位 ASCII 字符）
  AES-128-CBC，key = key.lower().encode()
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.request
from dataclasses import dataclass, field


def infer_kind(api: str, stype: int) -> str:
    """FongMi BaseLoader 分发：.py→py .js→js csp_→jar type0→xml type1/4→json CMS。

    FongMi 对 type=1/4 的 CMS 站点直接走网络请求（非 Spider 实例），
    测活工具对它们做 HTTP 探测（TODO v2），当前标记为不支持。
    """
    api_l = api.lower()
    if ".py" in api_l:
        return "py"
    if ".js" in api_l:
        return "js"
    if api.startswith("csp_"):
        return "jar"
    if stype == 0:
        return "xml"
    return "json"


@dataclass
class SiteDef:
    key: str
    name: str
    type: int
    api: str
    ext: str = ""
    jar: str = ""
    searchable: int | None = None
    # 探测时 api 可能已被下载到本地缓存；相对 import（./drpy-core-lite.min.js）
    # 必须按原始远程 URL 解析，不能按 cache 路径解析。
    api_base: str = ""

    @property
    def kind(self) -> str:
        # 注意 '.py'/'.js' 可能出现在查询串里（CMS api.php?...&ext=a.py），先剥查询再判
        api = (self.api or "").split("?")[0]
        if api.endswith(".py"):
            return "py"
        if api.endswith(".js"):
            return "js"
        if self.api.startswith("csp_"):
            return "jar"
        if self.type == 0:
            return "xml"
        if self.type in (1, 4):
            # FongMi type=1/4 CMS 站点走内置网络请求，非 Spider 实例 → HTTP 探测（v2）
            return "json"
        return "unknown"


@dataclass
class ConfigDoc:
    sites: list[SiteDef] = field(default_factory=list)
    spider_jar: str = ""
    name: str = ""


def fongmi_decode(data: str) -> str:
    """2423 解密；非 2423 原样返回。镜像 Java Decoder.cbc 切片（与 tvbox-manager crypto.py 同源）。

    Java 逻辑：dec = hex2byte(data) 整体转 UTF-8 字符串并 lower()；
    key = dec[2 : find("#$")]，iv = dec[-13:]，ct = hex2byte(data[find("2324")+4 : len-26])。
    """
    if not data.startswith("2423"):
        return data
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad

        def _pad_end(s: str) -> bytes:
            b = s.encode("utf-8")
            if len(b) > 16:
                raise ValueError("key/iv 超过 16 字节")
            return b + b"0" * (16 - len(b))

        data = "".join(data.split())
        raw = bytes.fromhex(data)
        dec = raw.decode("utf-8", errors="replace").lower()
        sep_pos = dec.find("#$")
        if sep_pos < 0:
            raise ValueError("缺少 #$ 分隔符")
        key = _pad_end(dec[2:sep_pos]).decode("utf-8")
        iv13 = dec[-13:]
        ct = bytes.fromhex(data[data.find("2324") + 4: len(data) - 26])
        pt = unpad(AES.new(key.encode("utf-8"), AES.MODE_CBC, _pad_end(iv13)).decrypt(ct), 16)
        return pt.decode("utf-8")
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"2423 解密失败: {e}") from e


def fongmi_roundtrip_ok(text: str, key: str | bytes) -> bool:
    """自检：加密再解密必须还原（与 tvbox-manager crypto.py 编码格式一致）。"""
    if isinstance(key, bytes):
        key = key.decode("utf-8", errors="replace")
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        def _pad_end(s: str) -> bytes:
            b = s.encode("utf-8")
            if len(b) > 16:
                raise ValueError("key/iv 超过 16 字节")
            return b + b"0" * (16 - len(b))

        eff = key.lower()
        kb = eff.encode("utf-8")
        if not 1 <= len(kb) <= 16:
            return False
        iv13 = os.urandom(6).hex() + "0"  # 13 个小写 hex 字符
        ct = AES.new(_pad_end(eff), AES.MODE_CBC, _pad_end(iv13)).encrypt(pad(text.encode("utf-8"), 16))
        # 与 tvbox-manager 相同的编码格式：整串 hex（key/ct/iv 均转 hex 文本）
        return fongmi_decode("2423" + kb.hex() + "2324" + ct.hex() + iv13.encode().hex()) == text
    except Exception:  # noqa: BLE001
        return False


def fetch_text(src: str, timeout: float = 30.0) -> str:
    """src = http url / 本地路径 / 原文 JSON。"""
    if src.startswith("http"):
        req = urllib.request.Request(src, headers={"User-Agent": "okhttp/4.10.0"})  # noqa: S310
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read()
        text = raw.decode("utf-8", errors="replace")
    else:
        import os

        if os.path.exists(src):
            with open(src, encoding="utf-8") as f:
                text = f.read()
        else:
            text = src
    return fongmi_decode(text)


def parse_config(text: str, config_base: str = "") -> ConfigDoc:
    """TVBox/FongMi JSON → ConfigDoc。宽容解析：容忍尾随逗号等。

    config_base：配置文件所在目录——站点 api 里 './js/xxx.js' 这类相对路径
    相对配置文件目录解析（FongMi 语义），不传则按当前工作目录。
    """
    doc = _json_relaxed(text)
    if not isinstance(doc, dict):
        raise ValueError("配置不是 JSON 对象")
    cfg = ConfigDoc()
    cfg.name = str(doc.get("spider_name") or doc.get("name") or "")
    cfg.spider_jar = str(doc.get("spider") or "")
    if cfg.spider_jar.startswith("./"):
        cfg.spider_jar = os.path.normpath(os.path.join(config_base, cfg.spider_jar)) if config_base else os.path.abspath(cfg.spider_jar)
    for s in doc.get("sites") or []:
        if not isinstance(s, dict):
            continue
        key = str(s.get("key") or "").strip()
        if not key:
            continue
        api = str(s.get("api") or "").strip()
        # 脏数据防御：api 混入名称后缀（如 './py/AppGet.py｜4k'）——'｜' 后是名称碎片，剥离
        if "｜" in api:
            api = api.split("｜")[0].strip()
        if api.startswith("./") or api.startswith(".\\"):
            api = os.path.normpath(os.path.join(config_base, api)) if config_base else os.path.abspath(api)
        cfg.sites.append(SiteDef(
            key=key,
            name=str(s.get("name") or key),
            type=int(s.get("type") or 0),
            api=api,
            ext=_normalize_ext(s.get("ext")),
            jar=str(s.get("jar") or ""),
        ))
    return cfg


def _normalize_ext(ext) -> str:
    """ext 可能是 str/dict/list/None → 统一为字符串（dict 序列化为 JSON，对齐 init 传参）。"""
    if ext is None:
        return ""
    if isinstance(ext, str):
        return ext.strip()
    try:
        return json.dumps(ext, ensure_ascii=False)
    except TypeError:
        return str(ext)


def _json_relaxed(text: str):
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(re.sub(r",\s*([}\]])", r"\1", text))
    except json.JSONDecodeError:
        return None


def load_config(src: str, config_base: str = "") -> ConfigDoc:
    """src 可为 URL / 文件路径 / 内联 JSON。文件路径时相对 api 相对该文件目录。"""
    import os

    if src.startswith("http://") or src.startswith("https://"):
        base = config_base
    elif os.path.exists(src):
        base = config_base or os.path.dirname(os.path.abspath(src))
    else:
        base = config_base
    return parse_config(fetch_text(src), config_base=base)


def infer_sites_from_dir(directory: str) -> list[SiteDef]:
    """把目录里的 .py/.js 文件当作单文件源测（无配置时）。"""
    import os

    out: list[SiteDef] = []
    for fn in sorted(os.listdir(directory)):
        path = os.path.join(directory, fn)
        if not os.path.isfile(path):
            continue
        if fn.endswith(".py"):
            out.append(SiteDef(key="py_" + hashlib.md5(fn.encode()).hexdigest()[:8], name=fn[:-3], type=3, api=path))
        elif fn.endswith(".js") and not fn.endswith(".min.js"):
            out.append(SiteDef(key="js_" + hashlib.md5(fn.encode()).hexdigest()[:8], name=fn[:-3], type=3, api=path))
    return out


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode()
