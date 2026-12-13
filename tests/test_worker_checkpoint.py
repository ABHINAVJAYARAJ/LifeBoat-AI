"""Checkpoint integrity and exact deterministic resumption (TESTING.md T02)."""

import os
import signal
import stat
import time

import numpy as np
import pytest
from lifeboat_worker import checkpoint, training
from lifeboat_worker.fence import Lease, StaticFence
from lifeboat_worker.identity import load_or_create

from .compute_helpers import run_cli, spawn_cli

FENCE = StaticFence(Lease("00000000-0000-0000-0000-000000000000", 0))


@pytest.fixture(scope="module")
def reference(tmp_path_factory):
    d = tmp_path_factory.mktemp("ref")
    result = training.train(str(d), 100, FENCE)
    return d / training.checkpoint_name(100), result


def test_encoding_is_deterministic_and_round_trips():
    arrays = {"a": np.arange(6, dtype=np.float64).reshape(2, 3), "b": np.array([1, -2], dtype=np.int64)}
    meta = {"step": 3, "rng": {"state": "123"}}
    data = checkpoint.encode(arrays, meta)
    assert data == checkpoint.encode(dict(reversed(arrays.items())), dict(reversed(meta.items())))
    out, out_meta = checkpoint.decode(data)
    assert out_meta == meta and all(np.array_equal(out[k], arrays[k]) for k in arrays)


@pytest.mark.parametrize("where", ["header", "body", "truncate", "trailing", "magic"])
def test_corruption_is_detected(where):
    data = bytearray(checkpoint.encode({"w": np.linspace(0, 1, 64)}, {"step": 1}))
    if where == "header":
        data[20] ^= 0x01
    elif where == "body":
        data[-5] ^= 0x01
    elif where == "truncate":
        data = data[:-8]
    elif where == "trailing":
        data += b"\0"
    else:
        data[0] ^= 0x01
    with pytest.raises(checkpoint.CheckpointCorrupt):
        checkpoint.decode(bytes(data))


def test_expected_hash_is_enforced():
    data = checkpoint.encode({"w": np.zeros(2)}, {})
    with pytest.raises(checkpoint.CheckpointCorrupt):
        checkpoint.decode(data, expected_sha256="0" * 64)


def test_object_dtypes_are_refused():
    with pytest.raises(ValueError):
        checkpoint.encode({"x": np.array(["a"], dtype=object)}, {})


def test_in_process_stop_at_40_and_resume_is_bitwise_exact(tmp_path, reference):
    ref_path, ref_result = reference
    first = training.train(str(tmp_path), 100, FENCE, stop_at_step=40)
    assert first["step"] == 40 and first["stopped_by_command"]
    second = training.train(str(tmp_path), 100, FENCE)
    assert second["restored_from"]["step"] == 40
    assert second["restored_from"]["sha256"] == first["checkpoint_sha256"]
    assert second["checkpoint_sha256"] == ref_result["checkpoint_sha256"]
    assert training.weights_equal(str(ref_path), str(tmp_path / training.checkpoint_name(100)))


def test_stop_at_non_chunk_boundary(tmp_path, reference):
    training.train(str(tmp_path), 100, FENCE, stop_at_step=37)
    assert checkpoint.latest(tmp_path)[0] == training.checkpoint_name(37)
    result = training.train(str(tmp_path), 100, FENCE)
    assert result["checkpoint_sha256"] == reference[1]["checkpoint_sha256"]


def test_checkpoint_contains_full_state(tmp_path):
    training.train(str(tmp_path), 100, FENCE, stop_at_step=40)
    arrays, meta, _ = checkpoint.read(tmp_path / training.checkpoint_name(40))
    assert {"param.W1", "adam_m.W1", "adam_v.W1", "perm"} <= set(arrays)
    assert {"step", "epoch", "cursor", "adam_t", "rng", "dataset_sha256", "workload_sha256"} <= set(meta)
    assert meta["step"] == 40 and meta["adam_t"] == 40


def test_checkpoint_for_another_workload_is_refused(tmp_path):
    training.train(str(tmp_path), 100, FENCE, stop_at_step=10)
    with pytest.raises(checkpoint.CheckpointCorrupt):
        training.train(str(tmp_path), 100, FENCE, cfg=training.TrainConfig(lr=0.02))


def test_new_process_resumes_exactly(tmp_path, reference):
    rc, stopped = run_cli(["train", "--key", "k", "--dir", "c", "--no-lease", "--stop-at", "40"], tmp_path)
    assert rc == 0 and stopped["step"] == 40
    rc, resumed = run_cli(["train", "--key", "k", "--dir", "c", "--no-lease"], tmp_path)
    assert rc == 0 and resumed["pid"] != stopped["pid"]
    assert resumed["restored_from"]["sha256"] == stopped["checkpoint_sha256"]
    assert resumed["checkpoint_sha256"] == reference[1]["checkpoint_sha256"]
    assert resumed["resource_class"] == "cpu"


def test_sigkill_mid_run_resumes_from_last_committed_checkpoint(tmp_path, reference):
    proc = spawn_cli(["train", "--key", "k", "--dir", "c", "--no-lease", "--delay-ms", "150"], tmp_path)
    deadline = time.time() + 30
    while time.time() < deadline:
        latest = checkpoint.latest(tmp_path / "c")
        if latest and latest[0] >= training.checkpoint_name(30):
            break
        time.sleep(0.02)
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    assert proc.returncode == -signal.SIGKILL
    name, digest = checkpoint.latest(tmp_path / "c")
    killed_at = int(name[5:11])
    assert 30 <= killed_at < 100
    rc, resumed = run_cli(["train", "--key", "k", "--dir", "c", "--no-lease"], tmp_path)
    assert rc == 0 and resumed["restored_from"] == {**resumed["restored_from"], "step": killed_at, "sha256": digest}
    assert resumed["checkpoint_sha256"] == reference[1]["checkpoint_sha256"]
    assert not list((tmp_path / "c").glob(".*.tmp"))


def test_corrupt_checkpoint_stops_the_worker(tmp_path):
    run_cli(["train", "--key", "k", "--dir", "c", "--no-lease", "--stop-at", "40"], tmp_path)
    path = tmp_path / "c" / training.checkpoint_name(40)
    data = bytearray(path.read_bytes())
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))
    rc, out = run_cli(["train", "--key", "k", "--dir", "c", "--no-lease"], tmp_path)
    assert rc == 5 and out["outcome"] == "checkpoint_corrupt"
    assert checkpoint.latest(tmp_path / "c")[0] == training.checkpoint_name(40)


def test_identity_key_is_private_and_stable(tmp_path):
    key = tmp_path / "id" / "worker.key"
    a = load_or_create(key)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert load_or_create(key).public_hex == a.public_hex
    key.chmod(0o644)
    with pytest.raises(PermissionError):
        load_or_create(key)


def test_stop_at_target_marks_stop_and_rejects_empty_chunks(tmp_path):

    with pytest.raises(ValueError):
        training.train(str(tmp_path / "z"), 10, FENCE, chunk_steps=0)
    out = training.train(str(tmp_path / "c"), 10, FENCE, chunk_steps=5, stop_at_step=10)
    assert out["step"] == 10 and out["stopped_by_command"]


def test_retry_after_torn_line_keeps_first_retried_row(tmp_path):
    from lifeboat_worker import risk

    exposure, shocks = risk.generate_inputs()
    out = tmp_path / "r.jsonl"
    out.write_text('{"row": 0, "job_id": "torn')
    agreement = "00000000-0000-0000-0000-000000000001"
    with pytest.raises(ValueError):
        risk.execute(agreement, exposure, shocks, [1], FENCE, out, chunk_rows=-1)
    assert risk.execute(agreement, exposure, shocks, [1, 2], FENCE, out) == 2
    assert [r["row"] for r in risk.read_results(out)] == [1, 2]


def test_stop_on_already_completed_training_is_not_a_stop(tmp_path):
    ckpt = str(tmp_path / "done")
    training.train(ckpt, 10, FENCE, chunk_steps=5)
    out = training.train(ckpt, 10, FENCE, chunk_steps=5, stop_at_step=10)
    assert out["step"] == 10 and not out["stopped_by_command"] and out["checkpoints"] == []


def test_malformed_latest_pointer_exits_checkpoint_corrupt(tmp_path):
    ckpt = tmp_path / "bad"
    training.train(str(ckpt), 10, FENCE, chunk_steps=5)
    (ckpt / "LATEST").write_text("garbage")
    rc, out = run_cli(
        ["train", "--key", str(tmp_path / "k"), "--dir", str(ckpt), "--no-lease", "--target", "20"], tmp_path
    )
    assert rc == 5 and out["outcome"] == "checkpoint_corrupt"
