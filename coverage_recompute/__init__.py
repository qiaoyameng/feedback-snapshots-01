"""版本化人群覆盖率的 Joblib 并行复算包。

业务口径（与任务说明一一对应）：

* 每条登记包含稳定成员编号 ``member_id``、统计所属日 ``stat_date``、
  登记发生号 ``registration_no`` 与资料入档时刻 ``archived_at``。
* 资格规则包含适用日期 ``applicable_from`` 与公布时刻 ``published_at``；
  审批记录包含资格变化生效日 ``effective_date``、审批时刻 ``approved_at``
  与入档时刻 ``archived_at``。
* 每个报表版本只使用其截止时刻（``cutoff_at``）前已入档的登记、规则、
  审批与服务回执。
* 同一成员同一天在两个站的相同有效登记只计一人：跨分片的登记事实在
  消费端按 ``(stat_date, member_id)`` 全局合并去重。
* 当日样本（有有效登记的成员）中，按版本口径判定合格者进入分母；
  合格成员当日存在服务回执则进入分子，且当天只计一次。
* 迟到更正（M-1001 资格自 2025-07-03 起撤销、2025-08 才入档）在 8 月
  更正版中按审批记录的生效日回溯，将该成员移出 2025-07-03 起各日的
  分子与分母；2025-07-02 不受影响。

并行入口直接使用仓库自带的 :class:`joblib.Parallel` /
:func:`joblib.delayed`，支持有序列表消费与 ``generator_unordered``
完成序消费；所有归并均为键控集合合并并在最后排序规范化，因此分片位置、
进程数与完成先后都不影响结果。
"""

from .dataio import load_dataset
from .engine import (
    DEFAULT_MATRIX_CONFIGS,
    DEFAULT_PRIMARY_CONFIG,
    Report,
    build_comparison,
    compute_report_serial,
    evaluate_drill,
    fingerprint_report,
    run_matrix,
    run_report,
)

__all__ = [
    "DEFAULT_MATRIX_CONFIGS",
    "DEFAULT_PRIMARY_CONFIG",
    "Report",
    "build_comparison",
    "compute_report_serial",
    "evaluate_drill",
    "fingerprint_report",
    "load_dataset",
    "run_matrix",
    "run_report",
]

__version__ = "1.0.0"
