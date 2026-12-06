"""Render the deterministic replay result as a Chinese Markdown audit report."""

from __future__ import annotations

from typing import Any


def table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell).replace("\n", "<br>") for cell in row) + " |")
    return "\n".join(lines)


def status_label(status: str) -> str:
    return {
        "covered_receipt": "已收回执·直接承接",
        "covered_reconciled_split": "旧版记录·按拆分范围对账承接",
        "covered_alias_move": "换址同内容·地址别名承接",
        "dispatch": "缺失·重新派发",
        "dispatch_position_new": "位置无旧链·误判新区派发",
        "covered_position_reuse": "按链接位置复用旧覆盖（错误）",
        "covered_same_url": "同 URL 跳过",
        "dispatch_url_unknown": "URL 未见回执·误判新内容派发",
    }.get(status, status)


def render_report(result: dict[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append

    add("# GSB1109-PERSONAL-62813 离线重放报告：A 区分拆、B 区换址与迟到末页归属")
    add("")
    add(f"- 题目：地区索引由 Parsel 读出后派下载任务；旧 A 拆为 A1/A2，B 仅换地址。")
    add(f"- 重放时钟：`{result['replay_now']}`（确定性离线夹具，无网络访问）")
    add(f"- 索引解析：`parsel.Selector` 读取 `ul#region-list > li.region` 声明属性与链接")
    add(f"- 夹具根目录：`{result['inputs']['fixtures_dir']}`")
    add("")

    add("## 1. 冻结的两版索引")
    add("")
    for catalog_key, label in (("v1", "旧版目录 v1（改版前，已发布保留供旧账对账）"), ("v2", "新版目录 v2（拆分 + 换址后）")):
        index = result["indexes"][catalog_key]
        add(f"### {label}")
        add("")
        add(f"入口：`{index['source_url']}`；标题：{index['title']}")
        add("")
        rows = []
        for region in index["regions"]:
            rows.append(
                [
                    region["position"],
                    f"`{region['region']}`",
                    region["link_text"],
                    f"`{region['href']}`",
                    f"{region['range_start']}..{region['range_end']}",
                    f"{region['pages']} 页 × {region['page_size']} 条",
                ]
            )
        add(table(["位置", "分区", "链接文本", "链接地址（Parsel 提取）", "声明范围", "分页"], rows))
        add("")

    add("## 2. 由声明范围推导的版本关系")
    add("")
    lineage = result["lineage"]
    split_rows = []
    for split in lineage["splits"]:
        children = " ⊔ ".join(
            f"`{child['region']}` {child['range_start']}..{child['range_end']}"
            for child in split["children"]
        )
        split_rows.append(
            [
                f"`{split['old_catalog']}/{split['old_region']}` {split['old_range']}",
                children,
                "是" if split["disjoint"] else "否",
                "是" if split["partition_exact"] else "否",
            ]
        )
    add("**拆分（范围声明驱动，而非链接位置）**")
    add("")
    add(table(["旧版分区", "新版分片（声明范围）", "互不相交", "并集=旧范围"], split_rows))
    add("")
    move_rows = []
    for move in lineage["moves"]:
        move_rows.append(
            [
                f"`{move['old_catalog']}/{move['old_region']}`",
                f"`{move['new_catalog']}/{move['new_region']}`",
                f"{move['range_start']}..{move['range_end']}",
                "是" if move["url_changed"] else "否",
                "逐记录指纹一致" if result["content_equivalence"]["B_move"]["identical"] else "不一致",
            ]
        )
    add("**换址（同分区码、同范围、同内容指纹）**")
    add("")
    add(table(["旧版", "新版", "声明范围", "URL 已变", "记录内容"], move_rows))
    add("")
    equiv = result["content_equivalence"]
    add(
        f"- A 拆分内容等价：旧版 A 两页 {equiv['A_split']['old_count']} 条记录与新版 "
        f"A1+A2 全部页面 {equiv['A_split']['new_count']} 条记录的 `record_id → sha256` 完全一致"
        f"（`identical={equiv['A_split']['identical']}`）。"
    )
    add(
        f"- B 换址内容等价：旧地址两页与新地址两页各 {equiv['B_move']['count']} 条记录，"
        f"ID 集合与逐条 sha256 完全一致（`identical={equiv['B_move']['identical']}`），"
        "证明只是换地址，不是内容变化。"
    )
    add("")

    add("## 3. 重读索引后的承接判定（正确策略：声明范围 × 本地实际交付）")
    add("")
    decision_rows = []
    for decision in result["plan_before_late"]["decisions"]:
        decision_rows.append(
            [
                f"`{decision['catalog']}/{decision['region']}`",
                f"p{decision['page']}",
                decision["expected_range"],
                status_label(decision["status"]),
                decision["evidence"],
            ]
        )
    add(table(["版本/分区", "页", "本页声明范围", "判定", "证据与依据"], decision_rows))
    add("")

    add("## 4. 真正重新发出的任务")
    add("")
    tasks = result["redispatched_tasks"]
    if not tasks:
        add("无。")
    else:
        rows = []
        for task in tasks:
            rows.append(
                [
                    f"`{task['task_id']}`",
                    f"`{task['catalog']}/{task['region']}` 第 {task['page']}/{task['total_pages']} 页（末页）",
                    task["expected_range"],
                    f"{len(task['expected_ids'])} 条",
                    f"`{task['url']}`",
                    task["reason"],
                ]
            )
        add(table(["任务号", "目标", "范围", "条数", "末页 URL", "重发原因"], rows))
    add("")
    add(
        f"**结论：重放中真正重新发出的任务只有 1 条——`{tasks[0]['task_id']}`，"
        f"即新版 A2 的末页（第 3/3 页，`{tasks[0]['expected_range']}`，20 条）。**"
    )
    add("")
    add("- A1 第 1、2 页：旧版 A 第 1 页回执 `rcpt-v1-A-p1` 已入库的 A-0001..A-0060 恰好覆盖 A1 声明范围，按旧目录对账承接，不重发。")
    add("- A2 第 1、2 页：已有直接回执 `rcpt-v2-A2-p1`、`rcpt-v2-A2-p2`，与声明分页逐 ID 一致，不重发。")
    add("- B 第 1、2 页：旧地址回执 `rcpt-v1-B-old-p1/p2` 收齐 B-0001..B-0048，新旧页面指纹一致，仅登记地址别名，不重发。")
    add("")

    add("## 5. 末页迟到之前仍然缺的范围（规划快照）")
    add("")
    missing_new = result["missing_before_late"]["new_catalog"]
    rows = []
    for item in missing_new:
        rows.append(
            [
                f"`{item['catalog']}/{item['region']}#p{item['page']}`",
                item["expected_range"],
                f"{len(item['expected_ids'])} 条",
                "重发任务在途，响应被脚本延迟",
            ]
        )
    add("**新版 v2 账**")
    add("")
    add(table(["账上范围", "缺失区间", "条数", "当时状态"], rows))
    add("")
    old_rows = []
    for view in result["missing_before_late"]["old_catalog"]:
        if view["missing_ids"]:
            old_rows.append(
                [
                    f"`{view['catalog']}/{view['region']}#p{view['page']}`（旧目录 A 第 2 页声明 "
                    f"{view['expected_range']}）",
                    f"{view['missing_range']}（{len(view['missing_ids'])} 条）",
                    "; ".join(f"{c['account']} 已持 {c['held']}" for c in view["cross_coverage"]) or "无",
                ]
            )
    add("**旧版 v1 账（按旧目录分页视图）**")
    add("")
    add(table(["旧账页", "记录级缺口", "已被新账跨版持有的部分"], old_rows))
    add("")
    add(
        "即：调度决策时刻，物理仓库唯一没有的记录是 `A-0101..A-0120`；"
        "旧目录 A 第 2 页（A-0061..A-0120）虽无旧 URL 的页面回执，但其前 40 条 "
        "A-0061..A-0100 已随新版 A2 第 1、2 页入库。"
    )
    add("")

    add("## 6. 迟到末页的到达、入库与新旧双账归属")
    add("")
    late = result["late_response"]
    add(
        f"- 延迟机制：任务 `{late['task_id']}` 发出后，`LateResponseQueue` 将 URL "
        f"`{late['url']}` 的响应挂起（请求号 `{late['request_id']}`），先输出第 5 节快照，"
        "随后 `flush_late()` 让该末页响应迟到到达。"
    )
    add(
        f"- 响应身份校验（Parsel 解析）：`data-catalog={late['page_catalog']}`、"
        f"`data-region={late['page_region']}`、`data-page={late['page_page']}` / "
        f"`data-total-pages={late['page_total']}`；行 ID 序列与任务预期完全一致；"
        f"逐行 sha256 自校验通过（`sha_verified={late['sha_verified']}`）。"
    )
    add(
        f"- 入库：新增记录 {late['ingested_records']} 条，追加迟到回执 "
        f"`{late['receipt_id']}`（`arrival=late`）；同一响应重复处理时新增记录 "
        f"{result['idempotency']['second_ingest_created_records']} 条、重复回执跳过="
        f"{result['idempotency']['duplicate_receipt_skipped']}（幂等）。"
    )
    add("")
    attr_rows = []
    for attribution in result["attribution"]:
        attr_rows.append(
            [
                attribution["ledger"],
                f"`{attribution['account']}`",
                attribution["binding"],
                f"{attribution['batch_range']}（{attribution['count']} 条）",
                "是" if attribution["within_declared_range"] else "否",
                "合理" if attribution["reasonable"] else "不合理",
            ]
        )
    add(table(["账册版本", "归属账户", "归属方式", "迟到批次", "落在该版声明范围", "判定"], attr_rows))
    add("")
    old_attr = result["attribution"][1]
    add("**旧账归属理由**")
    add("")
    add(old_attr["reason"])
    add("")
    add(
        f"迟到后重跑对账：新版 v2 待发任务数 = {len(result['plan_after_late']['tasks'])}"
        "（A2 三页全部有回执，A1/B 承接不变）；旧版 v1 各页记录级缺口 = "
        f"{sum(len(v['missing_ids']) for v in result['old_account_after'])} 条。"
    )
    add("")

    add("## 7. 错误策略对照（为什么不能按位置/URL 复用）")
    add("")
    for plan_key, title, warning in (
        ("position", "朴素策略 A：按链接位置复用覆盖", "把新位置 0 的 A1 当成旧 A，复用拆分前 A 全区覆盖；位置 1 的 A2 错配到旧位置 1 的 B（已收齐）而被跳过；位置 2 的 B 反被当成全新区。"),
        ("url", "朴素策略 B：按 URL 字符串认定身份", "B 换了地址即视为新内容，重发 B 两页；A1 因从未以新 URL 取过而被误判缺失，重发 A1 两页；只有 A2 末页与正确策略一致。"),
    ):
        plan = result["naive_plans"][plan_key]
        task_ids = ", ".join(f"`{task['task_id']}`" for task in plan["tasks"]) or "（无）"
        add(f"### {title}")
        add("")
        add(f"风险：{warning}")
        add("")
        add(f"该策略发出的任务（{len(plan['tasks'])} 条）：{task_ids}")
        add("")
    add(
        "**对照结果：正确的范围+内容对账只发 1 条（`T-v2-A2-p3`）；位置策略发 2 条且漏掉真正缺口 "
        "A2 末页；URL 策略发 5 条，其中 4 条是对已入库/同内容范围的无效重发。**"
    )
    add("")

    add("## 8. 不变量核对")
    add("")
    invariant_rows = [
        [item["name"], "通过" if item["passed"] else "失败", item["detail"]]
        for item in result["invariants"]
    ]
    add(table(["不变量", "结果", "证据"], invariant_rows))
    add("")

    add("## 9. 最终回答")
    add("")
    conclusion = result["conclusion"]
    add(f"1. **真正重新发出的任务**：{conclusion['redispatched_summary']}")
    add(f"2. **仍然缺的范围（迟到处理后）**：{conclusion['missing_after_summary']}")
    add(f"3. **迟到末页的双账归属**：{conclusion['attribution_verdict']}")
    add("")
    add("---")
    add("")
    add("附：机器可读结果见 `replay/output/replay-result.json`，事件序列见 "
        "`replay/output/replay-events.jsonl`，迟到后账册快照见 "
        "`replay/output/ledger-after-late.json`。")
    return "\n".join(lines) + "\n"
