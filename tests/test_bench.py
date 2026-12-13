"""The timing benchmark runs end to end (one repetition) and reports every metric."""

from lifeboat_worker import bench


def test_bench_smoke(tmp_path):
    out = bench.main(["--reps", "1", "--out", str(tmp_path / "b.json")])
    assert out["checkpoint"]["checkpoint_bytes"] > 0
    assert out["verification"]["rows"] == 1000
    for policy in ("full", "freivalds"):
        assert out["verification"][policy]["submit_batch_1000_rows_sign_and_commit"]["n"] == 1
    assert out["processes"]["process_resume_40_to_100"]["n"] == 1
