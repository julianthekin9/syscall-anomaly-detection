"""hids-np-stream: нарізка без паддингу, потокова оцінка, мітки L2 за (ts, tid), end-to-end на фікстурах tests/golden."""

import csv
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest
import torch

from syscall_hids.cli import np_stream
from syscall_hids.cli.np_stream import (
    attacker_flags,
    chunk_plan,
    read_recording_ns,
    score_sequences,
    stream_windows,
)
from syscall_hids.data.parsing import parse_log_line, read_recording
from syscall_hids.modules.models import ModelHParams, SyscallLSTM

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


@pytest.mark.parametrize("seq_len", [4, 8, 64])
@pytest.mark.parametrize("min_context", [1, 3, 4])
def test_chunk_plan_scores_every_event_once_with_enough_context(seq_len: int, min_context: int) -> None:
    for n in range(0, 3 * seq_len + 9):
        plan = chunk_plan(n, seq_len, min_context)
        scored: list[int] = []
        for s, n_in, keep_from in plan:
            assert 0 <= s and n_in >= 1 and s + n_in <= n - 1  # ціль s+n_in існує, паддингу немає
            assert n_in <= seq_len
            assert keep_from - s >= min_context  # у вікні моделі достатньо попередніх подій
            scored.extend(range(keep_from, s + n_in + 1))
        assert scored == list(range(min_context, n)), (n, plan)  # кожна подія рівно раз, у порядку


def test_chunk_plan_rejects_min_context_above_seq_len() -> None:
    with pytest.raises(ValueError, match="min_context"):
        chunk_plan(100, 4, 5)


def _model(vocab: int = 12, features: int = 2) -> SyscallLSTM:
    torch.manual_seed(0)
    hparams = ModelHParams(embed_dim_syscall=4, embed_dim_process=3, embed_dim_direction=2, embed_dim_arg_count=2,
                           features=("syscall", "process"), hidden_dim=8, num_layers=1, dropout=0.0)
    model = SyscallLSTM({"syscall": vocab, "process": 5}, hparams)
    return model.eval()


def _seq(n: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return np.stack([rng.integers(2, 12, n), rng.integers(1, 5, n)], axis=1).astype(np.int16)


def test_short_sequence_matches_direct_forward() -> None:
    model, seq = _model(), _seq(20, 1)
    (nll, rank), = score_sequences(model, [seq], seq_len=64, min_context=5, device=torch.device("cpu"), batch_size=4)
    assert np.isnan(nll[:5]).all() and np.isfinite(nll[5:]).all()
    assert (rank[:5] == 0).all() and (rank[5:] >= 1).all()
    with torch.no_grad():
        logits = model(torch.from_numpy(seq[:-1].astype(np.int64))[None])[0]
    expected = -torch.log_softmax(logits, -1)[torch.arange(19), torch.from_numpy(seq[1:, 0].astype(np.int64))]
    # коротка послідовність — одне вікно: оцінка події j = NLL цілі j з усіх j попередніх подій
    np.testing.assert_allclose(nll[5:], expected.numpy()[4:], rtol=1e-5)


def test_batching_with_other_lengths_does_not_change_scores() -> None:
    """Праве доповнення пакета не впливає на оцінки: послідовність поодинці і в пакеті з довшими дають те саме."""
    model = _model()
    seqs = [_seq(n, n) for n in (7, 40, 200, 6, 9)]
    cpu = torch.device("cpu")
    together = score_sequences(model, seqs, seq_len=16, min_context=5, device=cpu, batch_size=64)
    for seq, (nll, rank) in zip(seqs, together):
        (alone_nll, alone_rank), = score_sequences(model, [seq], seq_len=16, min_context=5, device=cpu, batch_size=1)
        np.testing.assert_allclose(nll, alone_nll, rtol=1e-5, equal_nan=True)
        np.testing.assert_array_equal(rank, alone_rank)
        assert np.isnan(nll[:5]).all() and np.isfinite(nll[5:]).all()


def test_sequence_not_longer_than_min_context_has_no_scores() -> None:
    nll, rank = score_sequences(_model(), [_seq(5, 0)], 16, 5, torch.device("cpu"), 4)[0]
    assert np.isnan(nll).all() and (rank == 0).all()


def test_stream_windows() -> None:
    idx = stream_windows(10, 4, 3)
    np.testing.assert_array_equal(idx, [[0, 1, 2, 3], [3, 4, 5, 6], [6, 7, 8, 9]])
    assert stream_windows(3, 4, 4).shape == (0, 4)
    assert stream_windows(8, 4, 4).shape == (2, 4)


def _write_sc(path: Path, n: int = 12) -> list[int]:
    ts = [1_631_268_162_003_438_805 + 7 * i for i in range(n)]
    rows = [f"{t} proc s{i % 3} > tid={i % 2 + 1} a=1" for i, t in enumerate(ts)]
    rows.insert(3, "garbage")
    rows.insert(5, f"{ts[4] + 1} proc switch > tid=1")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return ts


def test_read_recording_ns_matches_read_recording_and_keeps_exact_ts(tmp_path: Path) -> None:
    path = tmp_path / "r.sc"
    ts = _write_sc(path)
    lines, ts_ns = read_recording_ns(str(path))
    assert len(lines) == len(read_recording(str(path))) == len(ts)
    assert ts_ns.tolist() == ts  # float-секунди ParsedLine цього не гарантують


def test_attacker_flags_use_exact_ts_and_tid(tmp_path: Path) -> None:
    path = tmp_path / "r.sc"
    ts = _write_sc(path)
    lines, ts_ns = read_recording_ns(str(path))
    # мітки: події 2 і 3 (tid 1 і 2) і подія з правильним ts, але чужим tid
    label = tmp_path / "r.npz"
    np.savez(label, ts=np.array([ts[2], ts[3], ts[6]], dtype=np.int64), tid=np.array([1, 2, 2], dtype=np.int64))
    flags, n_labels = attacker_flags(lines, ts_ns, label)
    assert n_labels == 3
    assert np.flatnonzero(flags).tolist() == [2, 3]  # ts[6] має tid 1, а не 2


def _prepare_fixt(tmp_path: Path) -> Path:
    """FIXT з токеном tid= і мітками L2: у кожному abnormal-записі атакує потік 3 з рядка 500."""
    root = tmp_path / "data"
    shutil.copytree(GOLDEN_DIR / "data" / "FIXT", root / "FIXT")
    for path in (root / "FIXT").rglob("*.sc"):
        out, attackers = [], []
        for i, raw in enumerate(path.read_text(encoding="utf-8").splitlines()):
            fields = raw.split(" ")
            tid = i // 40 % 7 + 1
            fields.insert(4, f"tid={tid}")
            out.append(" ".join(fields))
            if path.parent.name == "abnormal" and tid == 3 and i >= 500:
                attackers.append((int(fields[0]), tid))
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
        if path.parent.name == "abnormal":
            labels = root / "labels" / "FIXT"
            labels.mkdir(parents=True, exist_ok=True)
            np.savez(labels / f"{path.stem}.npz", ts=np.array([a[0] for a in attackers], dtype=np.int64),
                     tid=np.array([a[1] for a in attackers], dtype=np.int64))
    return root


def _run(monkeypatch, tmp_path: Path, root: Path, extra: list[str]) -> Path:
    out_dir = tmp_path / "out"
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(sys, "argv", [
        "hids-np-stream", "--service", "FIXT", "--checkpoint", str(GOLDEN_DIR / "FIXT.pt"),
        "--dataset_root", str(root), "--val_step", "32", "--window", "64", "--out_dir", str(out_dir),
        "--model_dir", str(tmp_path / "models"), "--alphas", "0.01", "0.05", "--auc_alpha", "0.01", *extra,
    ])
    np_stream.main()
    return out_dir


@pytest.mark.parametrize("mode", ["record", "thread"])
def test_np_stream_end_to_end_and_attack_window_rules(tmp_path: Path, monkeypatch, mode: str) -> None:
    root = _prepare_fixt(tmp_path)
    out_dir = _run(monkeypatch, tmp_path, root, ["--stream_mode", mode])
    meta = json.loads((out_dir / "np_meta.json").read_text(encoding="utf-8"))
    c = meta["counts"]
    assert meta["stream_mode"] == mode
    assert c["attack_windows"] > 0
    assert c["test_windows_kept"] == c["test_windows_total"] - c["attack_record_windows_without_attacker"]
    with open(out_dir / "np_results.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 4 * 2
    for r in rows:
        assert float(r["alpha_val"]) <= float(r["alpha"])
        for key in ("recall", "precision", "f1", "fpr", "roc_auc", "record_fpr", "record_recall"):
            assert 0.0 <= float(r[key]) <= 1.0

    out2 = tmp_path / "out2"
    monkeypatch.setattr(sys, "argv", [
        "hids-np-stream", "--service", "FIXT", "--checkpoint", str(GOLDEN_DIR / "FIXT.pt"),
        "--dataset_root", str(root), "--val_step", "32", "--window", "64", "--out_dir", str(out2),
        "--model_dir", str(tmp_path / "models"), "--alphas", "0.01", "0.05", "--auc_alpha", "0.01",
        "--stream_mode", mode, "--attack_windows_without_attacker", "negative",
    ])
    np_stream.main()
    meta2 = json.loads((out2 / "np_meta.json").read_text(encoding="utf-8"))
    c2 = meta2["counts"]
    assert c2["test_windows_kept"] == c2["test_windows_total"] == c["test_windows_total"]
    assert c2["attack_windows"] == c["attack_windows"]  # позитиви ті самі, негативів більше


def test_np_stream_requires_labels_for_attack_recordings(tmp_path: Path, monkeypatch) -> None:
    root = _prepare_fixt(tmp_path)
    next((root / "labels" / "FIXT").glob("*.npz")).unlink()
    with pytest.raises(FileNotFoundError, match="no attacker labels"):
        _run(monkeypatch, tmp_path, root, ["--stream_mode", "record"])
