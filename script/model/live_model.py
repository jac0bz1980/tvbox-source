from dataclasses import dataclass, field
from typing import Optional, Dict, Any


@dataclass
class LiveItem:
    """
    tvbox lives直播分组对象
    {
      "name": "示例直播源",
      "type": 0,
      "url": "https://example.com/live.m3u",
      "playerType": 1,
      "epg": "http://epg.example.com/api?ch={name}&date={date}",
      "logo": "https://logo.example.com/{name}.png",
      "ua": "okhttp/3.15"
    }
    """
    # 必填字段
    name: str
    type: int
    url: str
    # 可选增强字段
    playerType: Optional[int] = None
    epg: Optional[str] = None
    logo: Optional[str] = None
    ua: Optional[str] = None
    # 捕获未知扩展字段
    additional: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        # 只输出 TVBox lives 标准字段；live_status/live_alive 等探测状态属于内部
        # 运行信息，不能混进订阅 JSON。
        d = {
            "name": self.name,
            "type": self.type,
            "url": self.url,
            "playerType": self.playerType,
            "epg": self.epg,
            "logo": self.logo,
            "ua": self.ua,
        }
        return {k: v for k, v in d.items() if v is not None}
