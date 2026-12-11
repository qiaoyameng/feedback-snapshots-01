"""旧格式三列报表。

历史上留下的报表只有三列：受理号、车间、处理状态（原文）。
新流程必须能重读这份事实（例如工单 17 的甲车间行显示已处理），
并按原文字面写回同格式，不改动历史列含义。
"""

import csv

from dispatch.store import STATUS_BAD
from dispatch.store import STATUS_CLAIMED
from dispatch.store import STATUS_COMPLETE_ZERO
from dispatch.store import STATUS_NEW
from dispatch.store import STATUS_STORED


LEGACY_STATUS = '已处理'

# 旧报表原文 -> 内部状态。未识别的原文保留在 history_facts.raw_status，
# 不擅自映射，避免把历史事实改写成今天的语义。
LEGACY_STATUS_MAP = {
    '已处理': STATUS_STORED,
    '处理中': STATUS_CLAIMED,
    '待处理': STATUS_NEW,
    '零结果': STATUS_COMPLETE_ZERO,
    '待核': STATUS_BAD,
}


def read_legacy_report(path):
    """读取三列 CSV，返回 ``[(intake_no, workshop, raw_status), ...]``。

    表头允许缺省；只认前三列，多余列忽略，保证旧文件原样可读。
    """
    facts = []
    with open(path, 'r', encoding='utf-8-sig', newline='') as handle:
        reader = csv.reader(handle)
        for line_no, row in enumerate(reader):
            if not row or not any(cell.strip() for cell in row):
                continue
            if line_no == 0 and row[0].strip() in ('受理号', 'intake_no'):
                continue
            intake_no = row[0].strip()
            workshop = row[1].strip() if len(row) > 1 else ''
            raw_status = row[2].strip() if len(row) > 2 else ''
            if not intake_no or not workshop:
                continue
            facts.append((intake_no, workshop, raw_status))
    return facts


def write_legacy_report(path, rows):
    """按旧三列格式写回，rows 为三元组序列（原文状态不翻译）。"""
    with open(path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['受理号', '车间', '处理状态'])
        for intake_no, workshop, raw_status in rows:
            writer.writerow([intake_no, workshop, raw_status])


def map_legacy_status(raw_status):
    """旧原文映射内部状态；未登记的原文返回 None 交由调用方留证。"""
    return LEGACY_STATUS_MAP.get(raw_status.strip())
