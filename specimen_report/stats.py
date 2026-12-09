"""仅由两侧均有效的配对计算的二维统计量。"""

from typing import Optional, Sequence, Tuple

import numpy as np

from .model import Pair


def pair_array(pairs: Sequence[Pair]) -> np.ndarray:
    """把配对按 (压力, 温度) 列方向排成二维数组。"""
    return np.asarray(
        [(pair.pressure, pair.temperature) for pair in pairs],
        dtype=float,
    )


def two_d_mean(pairs: Sequence[Pair]) -> Optional[np.ndarray]:
    """两维均值；无有效配对时为 None。"""
    if not pairs:
        return None
    return pair_array(pairs).mean(axis=0)


def two_d_covariance(pairs: Sequence[Pair]) -> Optional[np.ndarray]:
    """2x2 样本协方差（ddof=1）；配对少于 2 个时无法估计，返回 None。"""
    if len(pairs) < 2:
        return None
    return np.cov(pair_array(pairs), rowvar=False, ddof=1)


def overall_statistics(
    pairs: Sequence[Pair],
) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
    """整段层面的二维均值与总体协方差，输入只含两侧均有效的配对。"""
    return two_d_mean(pairs), two_d_covariance(pairs)


def coordinates(mean: Optional[np.ndarray]) -> Optional[Tuple[float, float]]:
    """把均值数组转成普通元组，便于打印与断言。"""
    if mean is None:
        return None
    return float(mean[0]), float(mean[1])
