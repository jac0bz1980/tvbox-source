"""按"内容身份"去重（第五十三批）。

旧实现的问题：
- CspSite 只看 key、CmsSite 只看域名（netloc），同 key 不同源被静默丢弃，
  同源不同 key 完全不合并，同域不同接口被误判成同一个；
- ``filter()`` 每次 ``used_sig.clear()``，本轮新站与缓存复用站各自一套签名集。

新实现：
- 身份由 :mod:`script.utils.dedup_identity` 统一计算，key 只作展示；
- 签名集合在同一个 DedupFilter 实例内跨多次 run 复用（新站先到先得，
  之后从缓存复用到的同身份站点不再重复进列表）；
- 同 key 不同身份 **不丢弃**，打 ``dedup_key_conflict`` 标记，导出层改名。
"""
from typing import List, Any, Dict, Set

from script.service.filter.base_filter import BaseFilter
from script.utils.log_helper import log_info
from script.utils.dedup_identity import identity_of, kind_of, bump


class DedupFilter(BaseFilter):
    """集合级内容身份去重过滤器。"""

    def __init__(self, share_across_runs: bool = True):
        self.share_across_runs = share_across_runs
        self.seen: Set[str] = set()
        self.key_sig: Dict[str, str] = {}
        self.sig_item: Dict[str, Any] = {}

    def filter(self, item_list: List[Any]) -> List[Any]:
        items = list(item_list or [])
        kind = kind_of(items[0]) if items else None
        if kind:
            bump(f"{kind}.raw", len(items))

        if not self.share_across_runs:
            self.seen.clear()

        result: List[Any] = []
        conflict = 0
        for item in items:
            sig = identity_of(item)
            if sig is not None:
                if sig in self.seen:
                    # 记录被合并条目的 key，便于排查"哪些别名归到了同一源"
                    rep = self.sig_item.get(sig)
                    key = str(getattr(item, "key", "") or "").strip()
                    rep_key = str(getattr(rep, "key", "") or "").strip() if rep is not None else ""
                    add = getattr(rep, "additional", None) if rep is not None else None
                    if key and key != rep_key and isinstance(add, dict):
                        aliases = add.setdefault("dedup_aliases", [])
                        if key not in aliases:
                            aliases.append(key)
                    continue
                self.seen.add(sig)
                self.sig_item[sig] = item

            key = str(getattr(item, "key", "") or "").strip()
            if key and sig is not None:
                prev = self.key_sig.get(key)
                if prev is None:
                    self.key_sig[key] = sig
                elif prev != sig:
                    conflict += 1
                    add = getattr(item, "additional", None)
                    if isinstance(add, dict):
                        add["dedup_key_conflict"] = True

            result.append(item)

        merged = len(items) - len(result)
        if kind:
            bump(f"{kind}.merged", merged)
            bump(f"{kind}.key_conflict", conflict)

        if merged or conflict:
            log_info(f"DedupFilter: 原始{len(items)} → 身份去重后{len(result)}"
                     f"（合并{merged}{'，key冲突' + str(conflict) if conflict else ''}）")
        else:
            log_info(f"DedupFilter: 原始{len(items)} → 去重后{len(result)}")
        return result
