"""
ProbeManager
- register(key, probe_inst) 注册探针，key如 "csp"/"cms"/"parse"/"live"
- run_all(input_map: Dict[str, List[Any]]) 传入 {key:模型列表}，分发到对应探针执行
- 返回同样结构的结果字典，key与输入保持一致；未注册key原样透传不处理

容错：单个探针抛异常时保留原始输入并记录错误，后续探针和导出仍会继续。
可选并行：parallel=True 时同时执行多个已注册探针（仅适合无相互依赖的阶段，
例如 script_probe / parse / live）。
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Any

from script.service.probe.base_probe import BaseProbe
from script.utils.log_helper import log_error, log_info


class ProbeManager:
    def __init__(self):
        self._probe_map: Dict[str, BaseProbe] = {}

    def register(self, key: str, probe: BaseProbe):
        """注册探针，key: csp / cms / parse / live"""
        self._probe_map[key] = probe

    def _run_one(self, key: str, item_list: List[Any]):
        probe = self._probe_map.get(key)
        if probe is None:
            log_info(f"ProbeManager key=[{key}] 未注册探针，直接透传")
            return item_list
        log_info(f"ProbeManager 执行探针 [{key}]，输入数量: {len(item_list)}")
        try:
            processed = probe.run(item_list)
        except Exception as exc:  # noqa: BLE001
            log_error(f"ProbeManager 探针[{key}]异常，保留原列表继续后续流程: "
                      f"{type(exc).__name__}: {str(exc)[:200]}")
            return item_list
        log_info(f"ProbeManager 探针[{key}]完成，输出数量: {len(processed)}")
        return processed

    def run_all(self, input_map: Dict[str, List[Any]],
                parallel: bool = False) -> Dict[str, List[Any]]:
        """
        :param input_map: {"csp":[...], "cms":[...], "parse":[...], "live":[...]}
        :param parallel: 是否并行执行多个已注册探针（调用方保证阶段间无依赖）
        :return: 同key字典，value为探针处理之后的模型列表；无注册探针的key直接原列表返回
        """
        result_map: Dict[str, List[Any]] = {}
        keys = list(input_map.keys())
        probe_keys = [k for k in keys if k in self._probe_map]
        passthrough_keys = [k for k in keys if k not in self._probe_map]
        for key in passthrough_keys:
            result_map[key] = input_map[key]
            log_info(f"ProbeManager key=[{key}] 未注册探针，直接透传")

        if parallel and len(probe_keys) > 1:
            log_info(f"ProbeManager 并行执行探针: {probe_keys}")
            with ThreadPoolExecutor(max_workers=len(probe_keys)) as ex:
                futures = {
                    ex.submit(self._run_one, key, input_map[key]): key
                    for key in probe_keys
                }
                for fut in as_completed(futures):
                    key = futures[fut]
                    try:
                        result_map[key] = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        log_error(f"ProbeManager 并行探针[{key}]异常，保留原列表: "
                                  f"{type(exc).__name__}: {str(exc)[:200]}")
                        result_map[key] = input_map[key]
            return result_map

        for key in probe_keys:
            result_map[key] = self._run_one(key, input_map[key])
        return result_map
