"""GSB1109-PERSONAL-62969 签约达成率工作簿生成与对账工具包。"""

from .domain import ENGINE_VERSION, Evaluation, evaluate_case
from .scenarios import (
    build_case_r1,
    build_case_r2_move,
    build_case_r2_scope,
    build_case_r3_pending,
    build_master,
    april_append_batch,
)

__all__ = [
    "ENGINE_VERSION",
    "Evaluation",
    "evaluate_case",
    "build_case_r1",
    "build_case_r2_move",
    "build_case_r2_scope",
    "build_case_r3_pending",
    "build_master",
    "april_append_batch",
]

__version__ = ENGINE_VERSION
