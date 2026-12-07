"""python-gitlab 适配层：读取同一 pipeline 的两个既有报告接口。

* ``pipeline.test_report_summary.get()`` → 摘要快照（自有口径，原样发布）
* ``pipeline.test_report.get()`` → pipeline 聚合的详细报告

对账与平台采纳逻辑不直接依赖本模块，便于用本地夹具测试；
这里只负责把真实 API 对象转成普通 dict 交给 :class:`ReportStore`。
"""

from __future__ import annotations

from typing import Any, Optional

try:  # python-gitlab 是本仓库的主体依赖，运行测试环境中必然可用。
    import gitlab
except ImportError:  # pragma: no cover - 允许纯逻辑环境导入包
    gitlab = None  # type: ignore[assignment]


def object_to_dict(obj: Any) -> dict[str, Any]:
    """把 python-gitlab RESTObject 转成可 JSON 序列化的普通 dict。"""
    if obj is None:
        return {}
    attributes = getattr(obj, "attributes", None)
    if isinstance(attributes, dict):
        return dict(attributes)
    if isinstance(obj, dict):
        return dict(obj)
    return dict(vars(obj))


def fetch_pipeline_reports(
    client: Any,
    project_id: int | str,
    pipeline_id: int | str,
) -> dict[str, Any]:
    """获取同一 pipeline 的 ``test_report_summary`` 与 ``test_report``。

    返回 ``{"summary": {...}, "detail": {...}}``，键名与 GitLab API 响应一致。
    """
    if gitlab is None and client is None:  # pragma: no cover
        raise RuntimeError("需要安装 python-gitlab 才能从 GitLab 拉取报告")

    project = client.projects.get(project_id)
    pipeline = project.pipelines.get(pipeline_id)
    summary_obj = pipeline.test_report_summary.get()
    detail_obj = pipeline.test_report.get()
    return {
        "summary": object_to_dict(summary_obj),
        "detail": object_to_dict(detail_obj),
        "pipeline": object_to_dict(pipeline),
    }


def build_client(url: str, token: Optional[str] = None, **kwargs: Any) -> Any:
    """构造 :class:`gitlab.Gitlab` 客户端（token 也可由调用方从环境读取）。"""
    if gitlab is None:  # pragma: no cover
        raise RuntimeError("需要安装 python-gitlab 才能连接 GitLab")
    return gitlab.Gitlab(url=url, private_token=token, **kwargs)
