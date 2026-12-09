"""试片双测通道（压力 / 温度）配对报告的数据模型。

术语对照：
- specimen（试片显示名）与 run（测次）共同构成唯一配对键，两套切分规则
  产生的读数即使试片同名，也不得跨测次凑对。
- side（侧）指两条测量通道：压力侧与温度侧。
- window（窗）是分批签收单位，每一侧对每个窗单独签收。
- edition（版次）标识同一材料的读数版本；获准补测以更高版次只覆盖本侧。
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, FrozenSet, List, Mapping, Optional, Tuple

import numpy as np

PairKey = Tuple[str, str]


class Side(str, Enum):
    """测量通道（窗的两侧）。"""

    PRESSURE = "pressure"
    TEMPERATURE = "temperature"


class WindowStatus(str, Enum):
    """窗的签收状态，严格由两侧实际签收范围推导。"""

    OPEN = "open"          # 两侧均未签收
    PARTIAL = "partial"    # 已有签收但存在缺报、冲突或另一侧未到
    COMPLETE = "complete"  # 两侧均签收，且无缺报、无同版冲突


@dataclass(frozen=True)
class Reading:
    """单侧、单窗、单测次的一张原始读数。"""

    specimen: str
    run: str
    side: Side
    window: str
    value: float
    edition: int = 0
    approved: bool = True


@dataclass(frozen=True)
class Receipt:
    """一侧一窗的签收记录。

    items 为该侧实际签收的 (试片, 测次) 范围；editions 记录每个范围项
    签收时的版次，正式结果只能引用与签收版次一致的读数。
    """

    window: str
    side: Side
    items: FrozenSet[PairKey]
    editions: Mapping[PairKey, int]


@dataclass(frozen=True)
class Conflict:
    """同版读数互相冲突，挂起待核，不产生有效读数。"""

    specimen: str
    run: str
    side: Side
    window: str
    edition: int
    values: Tuple[float, ...]


@dataclass(frozen=True)
class Pair:
    """两侧均有效、且同属一个 (试片, 测次, 窗) 的正式配对。"""

    specimen: str
    run: str
    window: str
    pressure: float
    temperature: float
    pressure_edition: int
    temperature_edition: int


@dataclass
class WindowReport:
    """单个窗的正式结果，只覆盖该窗两侧的实际签收范围。"""

    window: str
    status: WindowStatus
    signed_sides: FrozenSet[Side]
    pairs: List[Pair]
    missing: Dict[Side, List[PairKey]]
    conflicts: List[Conflict]
    mean: Optional[np.ndarray]
    covariance: Optional[np.ndarray]


@dataclass
class SegmentReport:
    """整段报告：逐窗结果与仅由有效配对得到的总体二维统计。"""

    window_reports: Dict[str, WindowReport]
    publishable_windows: List[str]
    pairs_by_key: Dict[Tuple[str, PairKey], Pair] = field(default_factory=dict)
    mean: Optional[np.ndarray] = None
    covariance: Optional[np.ndarray] = None

    def get_pair(self, window: str, specimen: str, run: str) -> Optional[Pair]:
        """按窗 + 试片 + 测次回查有效配对。"""
        return self.pairs_by_key.get((window, (specimen, run)))
