"""双时态归属测试的本地 pytest 配置。"""

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "performance: 百万级历史的增量重发布耗时与内存预算验收",
    )
