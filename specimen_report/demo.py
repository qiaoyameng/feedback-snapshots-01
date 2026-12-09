"""端到端演示：双切分规则下的压力 / 温度配对与按窗签收。

直接运行：``.venv/bin/python -m specimen_report.demo``
"""

import tempfile

import numpy as np

from specimen_report import (
    Reading,
    ReportingPipeline,
    Side,
    WindowMaterial,
    WindowStatus,
    find_conflicts,
    make_receipt,
    material_signature,
    remeasure_side,
)

P = Side.PRESSURE
T = Side.TEMPERATURE


def r(side, specimen, run, window, value, edition=0, approved=True):
    return Reading(
        specimen=specimen,
        run=run,
        side=side,
        window=window,
        value=value,
        edition=edition,
        approved=approved,
    )


def both(window, key, pressure, temperature, edition=0):
    specimen, run = key
    return [
        r(P, specimen, run, window, pressure, edition=edition),
        r(T, specimen, run, window, temperature, edition=edition),
    ]


def section(title):
    print(f"\n=== {title} ===")


def main():
    # 1) 试片显示名 S1 在两个测次重复，两套切分规则不得跨测次凑对。
    front_readings = (
        both("front", ("S1", "run-a"), 10.0, 20.0)
        + both("front", ("S1", "run-b"), 11.0, 22.0)
        + both("front", ("S2", "run-a"), 30.0, 40.0)
    )
    # 2) 后窗：压力侧有一张同版冲突待核；温度侧尚未交回。
    back_readings = [
        r(P, "S3", "run-a", "back", 50.0, edition=0),
        r(P, "S3", "run-a", "back", 50.7, edition=0),
        r(T, "S3", "run-a", "back", 60.0, edition=0),
    ]
    all_readings = front_readings + back_readings
    conflicts = find_conflicts(all_readings)
    section("同版冲突（挂起待核）")
    for conflict in conflicts:
        print(conflict)

    front_keys = [("S1", "run-a"), ("S1", "run-b"), ("S2", "run-a")]
    front_material = WindowMaterial(
        window="front",
        readings=tuple(front_readings),
        receipts=tuple(
            [
                make_receipt("front", P, front_keys, all_readings),
                make_receipt("front", T, front_keys, all_readings),
            ]
        ),
    )
    # 后窗只有压力侧签收（冲突版钉住，正式结果挂起），温度侧无签收记录。
    back_material = WindowMaterial(
        window="back",
        readings=tuple(back_readings),
        receipts=tuple(
            [make_receipt("back", P, [("S3", "run-a")], all_readings)]
        ),
    )

    with tempfile.TemporaryDirectory() as cache_dir:
        pipeline = ReportingPipeline(cache_dir=cache_dir, n_jobs=2)
        materials = {"front": front_material, "back": back_material}
        report = pipeline.run(materials, window_order=["front", "back"])

        section("逐窗正式结果（只与该窗两侧实际签收范围同版）")
        for window, window_report in report.window_reports.items():
            print(
                window,
                window_report.status.value,
                "signed=",
                sorted(side.value for side in window_report.signed_sides),
                "pairs=",
                [(pair.specimen, pair.run) for pair in window_report.pairs],
                "missing=",
                {
                    side.value: keys
                    for side, keys in window_report.missing.items()
                    if keys
                },
            )

        section("可查的有效配对（按试片 + 测次，不跨测次）")
        for key in front_keys:
            pair = report.get_pair("front", *key)
            print(key, "->", (pair.pressure, pair.temperature) if pair else None)

        section("前窗可单独发布；后窗未到不阻塞")
        print("publishable:", report.publishable_windows)
        assert "front" in report.publishable_windows
        assert report.window_reports["front"].status is WindowStatus.COMPLETE
        assert report.window_reports["back"].status is WindowStatus.PARTIAL

        section("总体二维均值 / 协方差（仅两侧均有效的配对）")
        print("mean:", np.round(report.mean, 4))
        print("covariance:\n", report.covariance)

        # 3) 压力侧获准补测（版次 1），只覆盖本侧；温度侧签收原样保留。
        section("单侧获准补测")
        fixed_back = remeasure_side(
            back_material, P, "S3", "run-a", value=51.0, edition=1
        )
        fixed_readings = list(fixed_back.readings)
        fixed_back = WindowMaterial(
            window="back",
            readings=fixed_back.readings,
            receipts=tuple(
                [make_receipt("back", P, [("S3", "run-a")], fixed_readings)]
            ),
        )
        print("back signature changed:",
              material_signature(fixed_back) != material_signature(back_material))
        print("front still cached:", pipeline.is_cached(front_material))

        # 4) 温度侧随后交回并同版签收，后窗才转为完整。
        completed_back = WindowMaterial(
            window="back",
            readings=fixed_back.readings,
            receipts=tuple(
                [
                    make_receipt("back", P, [("S3", "run-a")], fixed_readings),
                    make_receipt("back", T, [("S3", "run-a")], fixed_readings),
                ]
            ),
        )
        final = pipeline.run(
            {"front": front_material, "back": completed_back}
        )
        back_pair = final.get_pair("back", "S3", "run-a")
        print("back pair after both sides signed:",
              (back_pair.pressure, back_pair.temperature),
              "editions:",
              (back_pair.pressure_edition, back_pair.temperature_edition))
        print("back status:", final.window_reports["back"].status.value)
        print("final mean:", np.round(final.mean, 4))


if __name__ == "__main__":
    main()
