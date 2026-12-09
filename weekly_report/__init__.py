"""值班维修周报：明细、覆盖、中位耗时的日/周双口径复核样件。

模块划分：
- ``model``: 工单/日报分区/统计的领域模型与纯函数口径；
- ``seed``: 题面样件数据（同分钟 A=0、B=4、C 计划无读数等）；
- ``store``: 按日期分区的存储与带访问审计的日报补签（只读写受影响日/周）；
- ``ledger``: 只追加的发布记录台账（旧文件保持原发布记录，更正重发不多算）；
- ``workbook_builder``: 用 XlsxWriter 生成明细/日统计/周统计/趋势图/发布记录工作簿；
- ``verifier``: 独立重开 xlsx，比对图表缓存点与单元格源数据并核对全部验收数。

入口：在仓库根目录运行 ``.venv/bin/python build_weekly_report.py``。
"""

__all__ = [
    "model",
    "seed",
    "store",
    "ledger",
    "workbook_builder",
    "verifier",
]
