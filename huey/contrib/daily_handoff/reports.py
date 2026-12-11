"""可读日报成品的渲染与读写。

成品是 UTF-8 Markdown 文本，文件名包含逻辑日期、出件号与运行短号，
因此即使同一逻辑出件号被多个运行使用，磁盘产物也互不覆盖，并且
重新打开后仍可按实际文件核对。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .constants import (
    BATCH_SOURCE_LABELS,
    TRIGGER_LABELS,
)


def safe_filename(value: str) -> str:
    return re.sub(r'[^0-9A-Za-z一-鿿._-]+', '_', str(value)).strip('_')


def render_daily_report(*, issue_no: str, logical_date: str,
                        batch_name: str, trigger: str,
                        batch_source: str, attempt_no: int,
                        run_id: str, task_name: str | None,
                        original_params: dict[str, Any],
                        artifact_id: str, generated_at: str,
                        checksum: str | None = None,
                        extra_sections: list[str] | None = None) -> str:
    """渲染一份人可读的 Huey 日报（Markdown）。

    标题固定包含「日报 {issue_no}」，使 ``read_report`` 与网页都能
    直接把本地成品识别为 ``日报 17D`` 之类的交付物。
    """
    lines: list[str] = []
    lines.append('# Huey 日报 %s' % issue_no)
    lines.append('')
    lines.append('> 本文件是 Huey 日报交接的真实成品，由任务流水线写盘生成；'
                 '批名、触发方式与原始参数均逐字保留。')
    lines.append('')
    lines.append('## 交付标识')
    lines.append('')
    lines.append('- 出件号：**%s**' % issue_no)
    lines.append('- 日报标题：Huey 日报 %s' % issue_no)
    lines.append('- 逻辑日期：%s' % logical_date)
    lines.append('- 批名：**%s**' % batch_name)
    lines.append('- 批名来源：%s（`%s`）' % (
        BATCH_SOURCE_LABELS.get(batch_source, batch_source), batch_source))
    lines.append('- 触发方式：%s（`%s`）' % (
        TRIGGER_LABELS.get(trigger, trigger), trigger))
    lines.append('- 尝试编号：#%d' % attempt_no)
    lines.append('- 运行编号（Huey 任务 ID）：`%s`' % run_id)
    if task_name:
        lines.append('- Huey 任务名：`%s`' % task_name)
    lines.append('- 成品编号：`%s`' % artifact_id)
    lines.append('- 生成时间：%s' % generated_at)
    if checksum:
        lines.append('- 成品校验 SHA-256：`%s`' % checksum)
    lines.append('')
    lines.append('## 操作员/触发原参数')
    lines.append('')
    lines.append('```json')
    import json
    lines.append(json.dumps(original_params, ensure_ascii=False, indent=2,
                            sort_keys=True))
    lines.append('```')
    lines.append('')
    lines.append('## 日报正文')
    lines.append('')
    lines.append('本日「%s」批次 Huey 日报（%s，逻辑日期 %s，第 %d 次尝试）'
                 '已由真实 Huey 任务生成。' % (
                     batch_name, issue_no, logical_date, attempt_no))
    lines.append('')
    lines.append('- 队列任务动作可在交接入口的「真实任务动作」中按运行编号核对。')
    lines.append('- 来源回执把本成品与上述原参数、发布记录绑定为独立来源。')
    lines.append('')
    if extra_sections:
        for section in extra_sections:
            lines.append(section)
            lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def artifact_filename(*, logical_date: str, issue_no: str,
                      run_id: str) -> str:
    short_run = safe_filename(run_id)[-12:]
    return '%s_%s_%s.md' % (
        safe_filename(logical_date), safe_filename(issue_no), short_run)


def write_report_artifact(reports_dir: str | Path, *, content: str,
                          filename: str) -> Path:
    directory = Path(reports_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(content, encoding='utf-8')
    return path


def read_report_artifact(path: str | Path) -> str:
    return Path(path).read_text(encoding='utf-8')
