"""
moontv.json / moontv_encode.json(base58 编码) 导出器
读取 limit 配置做 csp、cms 数量截取；cms 切片前剔除涉黄站点
切片后处理 gh_temp 开头 key，重新分配动物 key、name
"""
import json
import base58
from pathlib import Path
from typing import Dict, Any
from urllib.parse import urlparse
from script.service.export.base_exporter import BaseExporter
from script.service.export.exporter_helper import safe_slice, filter_out_av_cms, rewrite_gh_temp_keys
from script.utils.dedup_identity import dedupe_models
from script.utils.log_helper import log_info


class MoonTvExporter(BaseExporter):
    def export(self, data: Dict[str, Any], output_dir: str) -> None:
        sub_dir = Path(output_dir) / "moontv"
        sub_dir.mkdir(parents=True, exist_ok=True)
        out_moontv = sub_dir / "moontv.json"
        out_encode = sub_dir / "moontv_encode.json"

        cms_list = filter_out_av_cms(data.get("cms", []))
        # 同一 CMS 源被不同订阅用不同 key 收录时只导出一次（身份去重，不按 key）
        cms_list = dedupe_models(cms_list, prefer="best", track=False)
        rewrite_gh_temp_keys(cms_list)

        moontv = {"cache_time": 9200, "api_site": {}}
        cms_sites = [s for s in cms_list if getattr(s, "type", None) == 1]
        for idx, sit in enumerate(cms_sites, start=1):
            sit_dict = sit.to_dict()
            api_val = sit_dict.get("api", "")
            name_val = sit_dict.get("name", "")
            p = urlparse(api_val)
            detail = f"{p.scheme}://{p.netloc}"
            moontv["api_site"][f"api_{idx}"] = {"name": name_val, "api": api_val, "detail": detail}

        with open(out_moontv, "w", encoding="utf-8") as f:
            json.dump(moontv, f, ensure_ascii=False, indent=2)
        log_info(f"✅ moontv.json 明文导出完成，路径:{out_moontv.absolute()}")

        raw_json = json.dumps(moontv, ensure_ascii=False)
        b58_encoded = base58.b58encode(raw_json.encode("utf-8")).decode("utf-8")
        with open(out_encode, "w", encoding="utf-8") as f:
            f.write(b58_encoded)
        log_info(f"✅ moontv_encode.json(base58)导出完成，路径:{out_encode.absolute()}")
