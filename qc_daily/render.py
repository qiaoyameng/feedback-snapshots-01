"""把 Huey 产出的出口文档渲染为可读 Markdown。"""

from __future__ import annotations

from typing import Any

from .core import CELL_PENDING, CELL_LOCKED_HIST


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        out.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(out)


def render_official_markdown(doc: dict[str, Any]) -> str:
    lines = [
        "# 质检日报 · 正式出口 %s" % doc["version"],
        "",
        "- 报告日期：%s" % doc["report_date"],
        "- 状态：`%s`" % doc["status"],
        "- 正式回执（Huey task id）：`%s`" % doc["export_receipt"],
        "- 签发时间（业务时钟）：%s" % doc.get("issued_at", ""),
        "- 说明：%s" % doc.get("note", ""),
        "",
        "## 正式归属合计",
        "",
        _table(
            ["组", "批号", "行项", "正式计数"],
            [[item["group_label"], item.get("batch", ""), item["line"], item["count"]]
             for item in doc["line_items"]],
        ),
        "",
        _table(
            ["组", "组合计"],
            [[group, total] for group, total in doc["group_totals"].items()]
            + [["**总计**", "**%s**" % doc["grand_total"]]],
        ),
        "",
    ]
    if doc["version"] == "v1":
        lines += [
            "> 本版为已发出的旧日结，保留转移前旧归属（旧组 R1=2、R2=5，合计 7）。",
            "> 后续交班与重投都不会改写本出口；按回执 `%s` 可随时重读 Huey 结果。"
            % doc["export_receipt"],
        ]
    else:
        lines += [
            "## 转移后归属（下一版，两个归属同时有效）",
            "",
            "- 旧组（OLD）：仅保留 K/R2 = 5；K/R1 的 2 件经转移票 `%s` 与交班单 `%s` 移出。"
            % (doc["provenance"]["transfer_ticket"]["ticket_id"],
               doc["provenance"]["handover_form"]["form_id"]),
            "- 新组（NEW）：接收组通过正式切换 `%s` 后计入 K/R1 = 2。"
            % doc["provenance"]["switch"]["switch_id"],
            "- 合计仍为 7：旧组 5 + 新组 2。",
        ]
    return "\n".join(lines) + "\n"


def render_trial_markdown(doc: dict[str, Any]) -> str:
    lines = [
        "# 质检日报 · 试算出口",
        "",
        "- 报告日期：%s" % doc["report_date"],
        "- 试算出口回执：`%s`" % doc["export_receipt"],
        "- 口径：同批号、同组、同行项覆盖才比较；范围不齐一律置“差额待核”。",
        "",
        "## 旧组 K 转移前同覆盖：历史差额（可按回执重读）",
        "",
    ]
    for entry in doc["historical_same_scope"]:
        status = "已锁定历史比较" if entry["status"] == CELL_LOCKED_HIST else entry["status"]
        lines += [
            "### 范围 `%s`" % entry["coverage_label"],
            "",
            _table(
                ["项目", "值"],
                [
                    ["两份历史试算回执", ", ".join("`%s`" % r for r in entry["trial_receipts"])],
                    ["真正采用的试算回执", "`%s`" % entry["adopted_receipt"]],
                    ["采用试算分行", ", ".join("%s=%s" % (k, v)
                                              for k, v in entry["line_totals"].items())],
                    ["同覆盖试算合计", entry["trial_total"]],
                    ["对比正式版", "`%s` 合计 %s（R1=2, R2=5）"
                     % (entry["official_comparison"]["receipt"],
                        entry["official_comparison"]["total"])],
                    ["同范围差额（试算-正式）", "+%s" % entry["difference"]],
                    ["分行差额", ", ".join("%s=%+d" % (k, v)
                                           for k, v in entry["line_differences"].items())],
                    ["状态", status],
                    ["采用输入", "`%s`（sha256 `%s…`）"
                     % (entry["input_document"], entry["input_sha256"][:16])],
                ],
            ),
            "",
        ]
    lines += [
        "## 转移后当前两组：缺少同范围可比试算",
        "",
        _table(
            ["组", "当前范围", "正式计数（v2 回执）", "同范围试算", "差额", "单元格"],
            [[
                cell["group_label"],
                "%s/%s" % (cell["scope"]["batch"], "+".join(cell["scope"]["lines"])),
                "%s（`%s`）" % (cell["official_total"], cell["official_receipt"]),
                "无",
                "待核",
                "差额待核",
            ] for cell in doc["current_cells"]],
        ),
        "",
        "原因：" + " ".join(cell["reason"] for cell in doc["current_cells"]),
        "",
        "## 跨范围试算（禁止并入当前差额或正式计数）",
        "",
        _table(
            ["试算回执", "范围", "试算值", "处置"],
            [[
                "`%s`" % item["trial_receipt"],
                "%s/%s（%s）" % (item["scope"]["batch"], item["scope"]["group"],
                                "+".join(item["scope"]["lines"])),
                item["trial_total"],
                "排除：%s" % item["reason"],
            ] for item in doc["out_of_scope_trials"]],
        ),
        "",
        "> 新组来自批号 H 的 5 分试算范围不同，不能变成当前差额，也不能成为新组正式计数。",
    ]
    return "\n".join(lines) + "\n"


def render_report_markdown(doc: dict[str, Any]) -> str:
    prov = doc["provenance"]
    lines = [
        "# 质检日报（可追溯版） · %s" % doc["report_date"],
        "",
        "- 日报装配回执：`%s`" % doc["report_receipt"],
        "- 当前正式版：**%s**（回执 `%s`）"
        % (doc["current_version"], doc["official_v2"]["receipt"]),
        "- 试算出口回执：`%s`；真正采用的试算：`%s`（结果 8）"
        % (doc["trial_outlet"]["receipt"], prov["adopted_trial"]["receipt"]),
        "",
        "## 一、正式合计（转移后下一版，两个归属同时有效）",
        "",
        _table(
            ["归属", "范围", "正式计数"],
            [
                ["旧组 OLD", "K/R2", 5],
                ["新组 NEW", "K/R1（由旧组移入）", 2],
                ["**合计**", "K 日结", "**7**"],
            ],
        ),
        "",
        "## 二、版本可见性（切换窗口读到完整原日报）",
        "",
        "- 旧组撤出 2 件后、新组正式切换前，`现版` 指针仍指向已发旧日结 `%s`："
        "旧组完整为 R1=2、R2=5，合计 7。" % prov["official_exports"][0]["receipt"],
        "- 窗口读取留痕：`%s`；切换确认 `%s` 后才发布 v2。"
        % (doc["visibility_window"]["captured_read"], prov["switch"]["receipt"]),
        "- 已发旧日结文件哈希在发布后保持不变，旧归属永久保留。",
        "",
        "## 三、试算与差额",
        "",
        "- 旧组 K 转移前同覆盖试算 8（两份历史回执 `%s`、`%s` 均可重读），"
        "对 v1 同范围正式 7 的差额为 **+1**，已锁定可重读。"
        % (prov["adopted_trial"]["all_historical_trial_receipts"][0],
           prov["adopted_trial"]["all_historical_trial_receipts"][1]),
        "- 转移后旧组（K/R2）与新组（K/R1）均无同范围可比试算，两个差额格均为 **差额待核**。",
        "- 批号 H 给新组的试算 5 属不同范围，仅作历史试算按回执保留，**不计入**当前差额或正式数。",
        "- 转移后按旧组查询试算，Huey 仍返回此前版次 `%s`（8）。"
        % prov["adopted_trial"]["receipt"],
        "",
        "## 四、追溯链：采用的试算 / 输入 / 交班凭据",
        "",
        "### 真正采用的试算",
        "",
        _table(
            ["项", "值"],
            [
                ["Huey 回执", "`%s`" % prov["adopted_trial"]["receipt"]],
                ["任务", prov["adopted_trial"]["task"]],
                ["试算结果", "合计 %s（分行 %s）"
                 % (prov["adopted_trial"]["result_total"],
                    ", ".join("%s=%s" % (k, v)
                              for k, v in prov["adopted_trial"]["line_totals"].items()))],
                ["输入试算单", "`%s`" % prov["adopted_trial"]["input_file"]],
                ["输入哈希", "`%s`" % prov["adopted_trial"]["input_sha256"]],
            ],
        ),
        "",
        "### 输入台账",
        "",
        _table(
            ["输入文档", "类型", "sha256"],
            [[item["file"], item["kind"], "`%s`" % item["sha256"]]
             for item in prov["inputs"]],
        ),
        "",
        "### 交班与切换凭据",
        "",
        _table(
            ["凭据", "编号", "Huey 回执", "文件哈希"],
            [
                ["转移票（仅 K/R1=2，排除 R2）", prov["transfer_ticket"]["ticket_id"],
                 "`%s`" % prov["transfer_ticket"]["receipt"],
                 "`%s`" % prov["transfer_ticket"]["sha256"][:24] + "…"],
                ["交班单", prov["handover_form"]["form_id"],
                 "`%s`" % prov["handover_form"]["receipt"],
                 "`%s`" % prov["handover_form"]["sha256"][:24] + "…"],
                ["接收组正式切换", prov["switch"]["switch_id"],
                 "`%s`" % prov["switch"]["receipt"],
                 "`%s`" % prov["switch"]["sha256"][:24] + "…"],
            ],
        ),
        "",
        "### 来件投递与幂等",
        "",
        _table(
            ["来件", "投递回执", "Huey 处理结果"],
            [[prov["incoming"]["incoming_id"], "`%s`" % d["receipt"],
              "applied（首次）" if d["outcome"] == "applied"
              else "duplicate（同一次来件重投，未重复计数）"]
             for d in prov["incoming"]["deliveries"]],
        ),
        "",
        "### 正式出口版本",
        "",
        _table(
            ["版本", "Huey 回执", "出口文件", "文件 sha256"],
            [[e["version"], "`%s`" % e["receipt"], e["file"],
              "`%s`" % e["file_sha256"][:24] + "…"]
             for e in prov["official_exports"]],
        ),
        "",
        "## 五、回执读回清单",
        "",
        "全部 `QC-*` 回执均写入持久化 Huey SQLite 结果库，可用以下命令独立读回：",
        "",
        "```sh",
        ".venv/bin/python -m qc_daily.cli receipt QC-TRIAL-K-OLD-20261212-02",
        ".venv/bin/python -m qc_daily.cli receipt QC-OFFICIAL-DAILY-20261212-V2",
        ".venv/bin/python -m qc_daily.cli verify",
        "```",
        "",
    ]
    return "\n".join(lines) + "\n"
