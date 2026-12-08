"""End-to-end drill harness at reduced scale (includes real subprocess kill)."""

from cloudevents.migration.drill import run_drill


def test_full_drill_passes_at_reduced_scale(tmp_path) -> None:
    report = run_drill(
        workdir=tmp_path / "drill",
        events=1000,
        workers=4,
        concurrent_events=300,
        supplement_count=10,
        crash_events=200,
        crash_at=40,
        seed=20261209,
    )
    assert report["all_passed"] is True, report
    assert report["scale"]["passed"] is True
    assert report["concurrent"]["passed"] is True
    assert report["crash_recovery"]["passed"] is True
    assert report["withdraw"]["passed"] is True
    assert report["scale"]["amplification"]["within_one_tenth_bytes"] is True
