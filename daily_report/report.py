"""Build the two separated daily outputs from the durable store.

* ``commits`` — one row per ``(project, full SHA)`` with every provenance
  link (which ref and which ordered page observation obtained it);
* ``ref_observations`` — one row per ``(project, kind, full name)`` for the
  round, carrying start/end heads, the ref's observation order, the ordered
  observation sequence and the scan status/gap details.

Writers emit ``report.json`` plus ``commits.csv``, ``ref_observations.csv``
and a human-readable ``daily_report.md``.
"""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .identity import (
    STATUS_DELETED,
    STATUS_PARTIAL,
    STATUS_UNOBSERVED,
)
from .store import ReportStore, utc_now_iso


def _load_project_meta(store: ReportStore, project_key: str) -> dict[str, Any]:
    row = store.conn.execute(
        "SELECT * FROM project_registry WHERE project_key=?", (project_key,)
    ).fetchone()
    return dict(row) if row else {"project_key": project_key}


def build_report(
    store: ReportStore, round_id: str, *, source_url: str | None = None
) -> dict[str, Any]:
    round_row = store.get_round(round_id)
    if round_row is None:
        raise KeyError(f"unknown round {round_id!r}")

    scans = store.list_scans(round_id)
    observations = store.list_observations(round_id)
    provenance = store.list_provenance_for_round(round_id)
    commit_rows = store.list_commits_for_round(round_id)

    sources_by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for link in provenance:
        sources_by_sha[link["sha"]].append(link)

    project_keys = sorted({s["project_key"] for s in scans} | {
        c["project_key"] for c in commit_rows
    })
    project_meta = {pk: _load_project_meta(store, pk) for pk in project_keys}

    # ---- commits table (deduped by project + full SHA) --------------------
    commits_out: list[dict[str, Any]] = []
    for commit in commit_rows:
        sources = sorted(
            sources_by_sha.get(commit["sha"], []),
            key=lambda s: (int(s["obs_seq"]), int(s["page"])),
        )
        ref_labels = sorted({f"{s['kind']}:{s['ref_name']}" for s in sources})
        commits_out.append(
            {
                "project_key": commit["project_key"],
                "project_path": project_meta.get(commit["project_key"], {}).get(
                    "project_path"
                ),
                "sha": commit["sha"],
                "short_id": commit["short_id"],
                "title": commit["title"],
                "author_name": commit["author_name"],
                "author_email": commit["author_email"],
                "authored_date": commit["authored_date"],
                "committed_date": commit["committed_date"],
                "message": commit["message"],
                "parent_ids": json.loads(commit["parent_ids_json"] or "[]"),
                "sources": [
                    {
                        "ref_kind": s["kind"],
                        "ref_name": s["ref_name"],
                        "ref_label": f"{s['kind']}:{s['ref_name']}",
                        "page": int(s["page"]),
                        "observation_seq": int(s["obs_seq"]),
                        "obs_id": s["obs_id"],
                    }
                    for s in sources
                ],
                "referenced_by_refs": ref_labels,
                "source_count": len(sources),
                "ref_count": len(ref_labels),
            }
        )

    # ---- ref observation table (one row per ref per round) ---------------
    obs_by_ref: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for obs in observations:
        if obs["kind"] and obs["ref_name"]:
            obs_by_ref[
                (obs["project_key"], obs["kind"], obs["ref_name"])
            ].append(obs)

    ref_rows: list[dict[str, Any]] = []
    for scan in scans:
        key_tuple = (
            scan["project_key"],
            scan["kind"],
            scan["name"],
        )
        ref_obs = sorted(
            obs_by_ref.get(key_tuple, []), key=lambda o: int(o["seq"])
        )
        sequence = [
            {
                "seq": int(o["seq"]),
                "type": o["obs_type"],
                "page": o["page"],
                "request_ref": o["request_ref"],
                "head_sha": o["head_sha"],
                "outcome": o["outcome"],
                "http_status": o["http_status"],
                "error": o["error"],
            }
            for o in ref_obs
        ]
        missing_pages = json.loads(scan["missing_pages_json"] or "[]")
        start_head = scan.get("start_head")
        end_head = scan.get("end_head")
        meta = project_meta.get(scan["project_key"], {})
        ref_rows.append(
            {
                "round_id": round_id,
                "project_key": scan["project_key"],
                "project_id": meta.get("project_id"),
                "project_path": meta.get("project_path"),
                "ref_kind": scan["kind"],
                "ref_name": scan["name"],
                "ref_key": f"{scan['project_key']}/{scan['kind']}/{scan['name']}",
                "ref_label": f"{scan['kind']}:{scan['name']}",
                "observation_order": int(scan["ref_order"]),
                "start_head": start_head,
                "start_page": int(scan["start_page"] or 1),
                "pinned_ref": scan.get("pinned_ref") or start_head,
                "end_head": end_head,
                "head_changed": bool(start_head and end_head and start_head != end_head),
                "status": scan["status"],
                "last_success_page": int(scan["last_success_page"] or 0),
                "last_success_sha": scan.get("last_success_sha"),
                "missing_pages": missing_pages,
                "missing_range": scan.get("missing_range"),
                "error": scan.get("error"),
                "first_obs_seq": scan.get("first_obs_seq"),
                "last_obs_seq": scan.get("last_obs_seq"),
                "observation_sequence": sequence,
                "sequence_seqs": [item["seq"] for item in sequence],
            }
        )

    status_counts: dict[str, int] = defaultdict(int)
    for row in ref_rows:
        status_counts[row["status"]] += 1

    shared_commits = [c for c in commits_out if c["ref_count"] >= 2]
    summary = {
        "round_id": round_id,
        "round_status": round_row["status"],
        "source_url": source_url,
        "generated_at": utc_now_iso(),
        "project_count": len(project_keys),
        "ref_row_count": len(ref_rows),
        "status_counts": dict(status_counts),
        "commit_count": len(commits_out),
        "provenance_link_count": len(provenance),
        "shared_commit_count": len(shared_commits),
        "observation_count": len(observations),
        "confirmed_deletions": [
            r["ref_label"] for r in ref_rows if r["status"] == STATUS_DELETED
        ],
        "unobserved_refs": [
            r["ref_label"] for r in ref_rows if r["status"] == STATUS_UNOBSERVED
        ],
        "partial_refs": [
            r["ref_label"] for r in ref_rows if r["status"] == STATUS_PARTIAL
        ],
    }

    return {
        "report_type": "daily-project-commits-and-ref-observations",
        "schema_version": 1,
        "round": {
            "round_id": round_id,
            "created_at": round_row["created_at"],
            "finished_at": round_row["finished_at"],
            "status": round_row["status"],
            "config": json.loads(round_row.get("config_json") or "{}"),
        },
        "summary": summary,
        "commits": commits_out,
        "ref_observations": ref_rows,
        "observations": observations,
        "attempts": store.list_attempts(round_id),
    }


# --------------------------------------------------------------------------- writers

def _flatten_sequence(row: dict[str, Any]) -> str:
    parts = []
    for item in row["observation_sequence"]:
        detail = item["type"]
        if item["page"] is not None:
            detail += f" p{item['page']}"
        if item["head_sha"]:
            detail += f" head={item['head_sha'][:12]}"
        detail += f" [{item['outcome']}"
        if item["http_status"] is not None:
            detail += f"/{item['http_status']}"
        detail += "]"
        parts.append(f"#{item['seq']} {detail}")
    return " | ".join(parts)


def write_commits_csv(report: dict[str, Any], path: Path) -> Path:
    fields = [
        "project_key",
        "project_path",
        "sha",
        "short_id",
        "title",
        "author_name",
        "committed_date",
        "ref_count",
        "source_count",
        "referenced_by_refs",
        "ref_sources",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for commit in report["commits"]:
            sources = "; ".join(
                f"{s['ref_label']}@page{s['page']}#obs{s['observation_seq']}"
                for s in commit["sources"]
            )
            writer.writerow(
                {
                    "project_key": commit["project_key"],
                    "project_path": commit["project_path"] or "",
                    "sha": commit["sha"],
                    "short_id": commit["short_id"] or "",
                    "title": commit["title"] or "",
                    "author_name": commit["author_name"] or "",
                    "committed_date": commit["committed_date"] or "",
                    "ref_count": commit["ref_count"],
                    "source_count": commit["source_count"],
                    "referenced_by_refs": "; ".join(commit["referenced_by_refs"]),
                    "ref_sources": sources,
                }
            )
    return path


def write_refs_csv(report: dict[str, Any], path: Path) -> Path:
    fields = [
        "round_id",
        "project_key",
        "project_id",
        "project_path",
        "ref_kind",
        "ref_name",
        "ref_key",
        "observation_order",
        "start_head",
        "start_page",
        "end_head",
        "head_changed",
        "status",
        "last_success_page",
        "missing_pages",
        "missing_range",
        "error",
        "first_obs_seq",
        "last_obs_seq",
        "observation_sequence",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in report["ref_observations"]:
            writer.writerow(
                {
                    key: (
                        json.dumps(row[key], ensure_ascii=False)
                        if key == "missing_pages"
                        else row.get(key)
                        if key != "observation_sequence"
                        else _flatten_sequence(row)
                    )
                    for key in fields
                }
            )
    return path


def write_markdown(report: dict[str, Any], path: Path) -> Path:
    s = report["summary"]
    lines: list[str] = []
    lines.append("# 日报：项目提交与引用观察记录")
    lines.append("")
    lines.append(f"- 轮次（round）：`{s['round_id']}`（状态：{s['round_status']}）")
    if s.get("source_url"):
        lines.append(f"- 数据源（python-gitlab）：`{s['source_url']}`")
    lines.append(f"- 生成时间（UTC）：{s['generated_at']}")
    lines.append(
        f"- 引用观察行：{s['ref_row_count']}；去重提交：{s['commit_count']}；"
        f"提交-引用归属：{s['provenance_link_count']}；"
        f"被多个引用采到的提交：{s['shared_commit_count']}"
    )
    lines.append(
        "- 状态计数："
        + ", ".join(f"{k}={v}" for k, v in sorted(s["status_counts"].items()))
    )
    lines.append("")

    lines.append("## 一、各引用观察记录（同名分支与标签各占一行）")
    lines.append("")
    lines.append(
        "| 观察顺序 | 项目 | 类别 | 完整名称 | 起始头 | 起始页 | 结束头 | 状态 | "
        "最后成功页 | 缺失范围 | 观察序号 |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for row in report["ref_observations"]:
        lines.append(
            "| {order} | {proj} | {kind} | `{name}` | `{start}` | {spage} | `{end}` | "
            "{status} | {lastp} | {missing} | {seqs} |".format(
                order=row["observation_order"],
                proj=row.get("project_path") or row["project_key"],
                kind=row["ref_kind"],
                name=row["ref_name"],
                start=(row["start_head"] or "—")[:12],
                spage=row["start_page"],
                end=(row["end_head"] or "—")[:12],
                status=row["status"],
                lastp=row["last_success_page"],
                missing=(row["missing_range"] or "—").replace("|", "/"),
                seqs=", ".join(str(x) for x in row["sequence_seqs"]) or "—",
            )
        )
    lines.append("")

    lines.append("## 二、确认删除与未观测（严格分开）")
    lines.append("")
    lines.append("**确认删除**（实际核对请求返回 404）：")
    if s["confirmed_deletions"]:
        for label in s["confirmed_deletions"]:
            lines.append(f"- `{label}`")
    else:
        lines.append("- （无）")
    lines.append("")
    lines.append("**仍未观测**（核对请求失败或本轮未取得成功核对，不等于删除）：")
    if s["unobserved_refs"]:
        for label in s["unobserved_refs"]:
            lines.append(f"- `{label}`")
    else:
        lines.append("- （无）")
    lines.append("")
    lines.append("**部分完成**（旧链续页缺失，已报缺失范围与最后成功页，并另记新头）：")
    if s["partial_refs"]:
        for label in s["partial_refs"]:
            lines.append(f"- `{label}`")
    else:
        lines.append("- （无）")
    lines.append("")

    lines.append("## 三、项目提交（按项目 + 完整 SHA 只录一次，附取得来源）")
    lines.append("")
    lines.append(
        "| 项目 | 完整 SHA | 标题 | 作者 | 提交时间 | 取得引用与分页观察 |"
    )
    lines.append("|---|---|---|---|---|---|")
    for commit in report["commits"]:
        sources = "<br>".join(
            f"`{src['ref_label']}` p{src['page']} (obs #{src['observation_seq']})"
            for src in commit["sources"]
        )
        lines.append(
            "| {proj} | `{sha}` | {title} | {author} | {date} | {sources} |".format(
                proj=commit.get("project_path") or commit["project_key"],
                sha=commit["sha"],
                title=(commit["title"] or "").replace("|", "/"),
                author=commit["author_name"] or "",
                date=commit["committed_date"] or "",
                sources=sources or "—",
            )
        )
    lines.append("")

    lines.append("## 四、有序观察日志")
    lines.append("")
    lines.append("| seq | 类型 | 引用 | 页 | 头/目标 | 结果 | HTTP | 错误 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for obs in report["observations"]:
        ref = (
            f"{obs['kind']}:{obs['ref_name']}"
            if obs.get("kind") and obs.get("ref_name")
            else (obs.get("kind") or "—")
        )
        target = obs.get("head_sha") or obs.get("request_ref") or ""
        lines.append(
            "| {seq} | {typ} | {ref} | {page} | `{target}` | {outcome} | {http} | {err} |".format(
                seq=obs["seq"],
                typ=obs["obs_type"],
                ref=ref,
                page=obs["page"] if obs["page"] is not None else "—",
                target=str(target)[:12],
                outcome=obs["outcome"],
                http=obs["http_status"] if obs["http_status"] is not None else "—",
                err=(obs.get("error") or "").replace("|", "/")[:120],
            )
        )
    lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_outputs(report: dict[str, Any], out_dir: str | Path) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "report.json"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    commits_path = write_commits_csv(report, out / "commits.csv")
    refs_path = write_refs_csv(report, out / "ref_observations.csv")
    md_path = write_markdown(report, out / "daily_report.md")
    return {
        "json": json_path,
        "commits_csv": commits_path,
        "refs_csv": refs_path,
        "markdown": md_path,
    }
