"""Вікна по потоках: токен tid=, паддинг коротких потоків, NaN на позиціях паддингу."""

import numpy as np
import pytest
import torch
import torch.nn.functional as F

from syscall_hids.data.parsing import parse_log_line
from syscall_hids.data.sequences import PAD_TARGET, encode_recording, make_sequences, recording_windows
from syscall_hids.modules.scoring import aggregate_window_scores, compute_step_scores

FEATURES = ["syscall"]
VOCABS = {"syscall": {"<PAD>": 0, "<UNK>": 1, **{f"s{i}": i + 2 for i in range(20)}}}


def _line(i: int, tid: int | None):
    token = "" if tid is None else f" tid={tid}"
    return parse_log_line(f"{1000 + i} proc s{i % 20} >{token} a=1 b=2")


def test_tid_token_is_not_an_argument() -> None:
    with_tid, without = _line(0, 7), _line(0, None)
    assert with_tid.tid == 7 and without.tid is None
    assert with_tid.arg_count == without.arg_count == 2


def test_threads_are_separated_and_short_ones_padded() -> None:
    # потік 1: 10 строк, потік 2: 3 строки, потік 3: 1 строка (без цілей)
    tids = [1, 2, 1, 1, 2, 1, 1, 2, 1, 1, 1, 1, 1, 3]
    lines = [_line(i, t) for i, t in enumerate(tids)]
    rows = encode_recording(VOCABS, lines, FEATURES, 0)
    X, y = recording_windows(VOCABS, lines, FEATURES, 0, seq_len=4, step=4, per_thread=True)

    first = rows[[i for i, t in enumerate(tids) if t == 1]]
    X1, y1 = make_sequences(first, 4, 4)
    np.testing.assert_array_equal(X[: len(X1)], X1)
    np.testing.assert_array_equal(y[: len(y1)], y1)

    second = rows[[1, 4, 7], 0]
    assert len(X) == len(X1) + 1
    np.testing.assert_array_equal(X[-1, :, 0], [second[0], second[1], 0, 0])
    np.testing.assert_array_equal(y[-1, :, 0], [second[1], second[2], PAD_TARGET, PAD_TARGET])


def test_without_per_thread_nothing_changes() -> None:
    lines = [_line(i, i % 2) for i in range(20)]
    X, y = recording_windows(VOCABS, lines, FEATURES, 0, seq_len=4, step=2, per_thread=False)
    X0, y0 = make_sequences(encode_recording(VOCABS, lines, FEATURES, 0), 4, 2)
    np.testing.assert_array_equal(X, X0)
    np.testing.assert_array_equal(y, y0)


def test_per_thread_requires_tid() -> None:
    with pytest.raises(ValueError, match="tid"):
        recording_windows(VOCABS, [_line(0, None)] * 5, FEATURES, 0, 4, 4, True)


@pytest.mark.parametrize("agg", ["quantile", "max", "mean"])
def test_padded_window_score_uses_real_steps_only(agg: str) -> None:
    torch.manual_seed(0)
    logits = torch.randn(2, 6, 8)
    targets = torch.randint(0, 8, (2, 6, 1))
    targets[1, 3:] = PAD_TARGET
    scores = aggregate_window_scores(compute_step_scores(logits, targets), agg, 0.9)
    for row, n in ((0, 6), (1, 3)):
        expected = aggregate_window_scores(
            compute_step_scores(logits[row : row + 1, :n], targets[row : row + 1, :n]), agg, 0.9
        )
        torch.testing.assert_close(scores[row : row + 1], expected)
    loss = F.cross_entropy(logits.reshape(-1, 8), targets.reshape(-1), ignore_index=PAD_TARGET)
    assert torch.isfinite(loss)


def test_pad_short_threads_false_drops_short_threads() -> None:
    # потік 1: 10 строк (є вікна), потік 2: 3 строки (коротший за seq_len + 1 = 5), потік 3: 1 строка
    tids = [1, 2, 1, 1, 2, 1, 1, 2, 1, 1, 1, 1, 1, 3]
    lines = [_line(i, t) for i, t in enumerate(tids)]
    rows = encode_recording(VOCABS, lines, FEATURES, 0)
    X, y = recording_windows(VOCABS, lines, FEATURES, 0, seq_len=4, step=4, per_thread=True, pad_short_threads=False)
    first = rows[[i for i, t in enumerate(tids) if t == 1]]
    X1, y1 = make_sequences(first, 4, 4)
    np.testing.assert_array_equal(X, X1)
    np.testing.assert_array_equal(y, y1)
    assert not (y == PAD_TARGET).any()  # паддингу в цілях немає
