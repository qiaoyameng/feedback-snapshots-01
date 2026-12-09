#!/usr/bin/env python3
"""按工单追溯每个发布版本采用的办理段、承诺时限与状态票。

用法：
    .venv/bin/python workorder_diagnostic/bin/query_order.py WO-20261201-007
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_DIR))

from diag import acceptance, core  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="单工单跨版本票证追溯")
    parser.add_argument("order_id")
    parser.add_argument("--db", type=Path, default=core.DEFAULT_DB)
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    trace = acceptance.order_trace(args.db, args.order_id)
    if args.json:
        print(json.dumps(trace, ensure_ascii=False, indent=2))
        return 0

    print(f"工单 {args.order_id} 各发布版本结论：")
    for v in trace["versions"]:
        print(
            f"  [{v['release_code']}] {v['release_label']} "
            f"业务截止={v['business_cutoff_at']} 证据截止={v['evidence_cutoff_at']}\n"
            f"      状态={v['state_label']}({v['state_class']}) "
            f"已结段={v['closed_segment_minutes']}min 在途={v['open_segment_minutes']}min "
            f"真结={v['true_closed_minutes']}min 承诺={v['promise_minutes']}min "
            f"SLA={v['sla_result']}"
            + (f" 缺证={v['missing_closure_evidence']}" if v["missing_closure_evidence"] else "")
        )
        print(f"      采用票: {v['used_ticket_ids']}")

    print("\n票证明细（release × ticket）：")
    for p in trace["provenance"]:
        print(
            f"  [{p['release_code']}] {p['ticket_id']} {p['ticket_kind_label']} "
            f"admitted={p['admitted']} decision={p['decision']} used_for={p['used_for']}\n"
            f"      业务={p['biz_at']} 到达={p['evidence_at']} 来源={p['source_table']}:{p['source_row_id']} "
            f"状态={p['status_value']}\n      {p['title']}"
        )
    print("\n点查执行计划：")
    for line in trace["query_plan"]:
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
