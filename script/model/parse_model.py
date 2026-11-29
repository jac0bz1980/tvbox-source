from dataclasses import dataclass, field
from typing import Optional, Dict, Any

@dataclass
class ParseItem:
    # ---------------------- TVBox parses标准输出字段 ----------------------
    name: Optional[str] = None
    type: int = 1
    url: Optional[str] = None
    ext: Optional[Dict[str, Any]] = None

    # ---------------------- 探测内部状态，不输出json ----------------------
    additional: Dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> Optional[str]:
        return self.additional.get("status")

    @status.setter
    def status(self, val: Optional[str]):
        self.additional["status"] = val

    @property
    def ffmpeg_speed(self) -> Optional[float]:
        return self.additional.get("latency")

    @ffmpeg_speed.setter
    def ffmpeg_speed(self, val: Optional[float]):
        self.additional["latency"] = val

    def to_dict(self) -> Dict[str, Any]:
        """输出parses标准json，过滤None值"""
        d = {
            "name": self.name,
            "type": self.type,
            "url": self.url,
            "ext": self.ext,
        }
        return {k: v for k, v in d.items() if v is not None}
