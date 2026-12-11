"""日报交接子系统的异常类型。"""

from __future__ import annotations


class DailyHandoffError(Exception):
    """日报交接子系统的基础异常。"""


class InvalidBatchName(DailyHandoffError, ValueError):
    """显式提交的批名不符合原规则（空白或非字符串）。

    原规则：操作员显式提交时批名必须是去掉首尾空白后非空的字符串。
    周期任务缺省批名时才允许回落到设置默认值「晨班」；显式空白批名
    永远不会被偷偷替换成默认名。
    """

    def __init__(self, raw_batch_name):
        self.raw_batch_name = raw_batch_name
        rendered = repr(raw_batch_name)
        super().__init__(
            '批名不能为空（收到 %s）：显式提交的空白批名按原规则拒收，'
            '不会回落到设置默认批名「晨班」。' % rendered)


class AmbiguousReportError(DailyHandoffError):
    """同一个出件号对应多份成品，查询时必须给出 run_id 或逻辑日期。"""

    def __init__(self, issue_no, matches):
        self.issue_no = issue_no
        self.matches = matches
        super().__init__(
            '出件号 %s 对应 %d 份成品，请用 run_id / logical_date / '
            'attempt_no 定位：%s' % (issue_no, len(matches), matches))


class UnknownRunError(DailyHandoffError):
    def __init__(self, run_id):
        self.run_id = run_id
        super().__init__('交接记录中找不到运行 %s' % run_id)
