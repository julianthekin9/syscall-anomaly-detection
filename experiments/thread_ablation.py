"""Порівняння моделей з вікнами по всьому запису та по потоках (--per_thread).

Вікна у варіантів різні, тому поряд з віконними метриками рахуються метрики на рівні записів і тривіальні
базові лінії: чи не відрізняється атака вже довжиною вікна або кількістю вікон.
Пороги беруться лише з validation, атаки для їх вибору не використовуються.

    python experiments/thread_ablation.py --service CVE-2012-2122 --dataset_root /content/data \
        --models base_s123=runs/base/models thread_s123=runs/thread/models --out ablation.json
"""

import argparse
import json

import numpy as np
import torch
from sklearn.metrics import roc_auc_score

from syscall_hids.data.layout import recording_files, test_recording_files
from syscall_hids.data.parsing import read_recording
from syscall_hids.data.sequences import PAD_TARGET, recording_windows
from syscall_hids.modules.scoring import aggregate_window_scores, compute_step_scores
from syscall_hids.tools.checkpoint import checkpoint_features, load_model


def score_files(model, checkpoint: dict, files: list, step: int, device, batch_size: int) -> list[tuple]:
    """Для кожного запису: (оцінки вікон, кількість справжніх кроків у кожному вікні)."""
    result = []
    for path in files:
        X, y = recording_windows(
            checkpoint["vocabs"], read_recording(str(path)), *checkpoint_features(checkpoint),
            checkpoint["seq_len"], step, checkpoint.get("per_thread", False),
        )
        if not len(X):
            continue
        scores = []
        with torch.no_grad():
            for i in range(0, len(X), batch_size):
                xb = torch.from_numpy(X[i : i + batch_size]).long().to(device)
                yb = torch.from_numpy(y[i : i + batch_size]).long().to(device)
                scores.append(aggregate_window_scores(
                    compute_step_scores(model(xb), yb), checkpoint["window_agg"], checkpoint["window_agg_quantile"]
                ).cpu().numpy())
        result.append((np.concatenate(scores), (y[..., 0] != PAD_TARGET).sum(axis=1)))
    return result


def threshold_at(val_scores: np.ndarray, alpha: float) -> float:
    """Найменший поріг серед оцінок val, для якого частка val з оцінкою > порога не перевищує alpha."""
    ordered = np.sort(val_scores)[::-1]
    return float(ordered[min(int(alpha * len(ordered)), len(ordered) - 1)])


def auc(normal: np.ndarray, attack: np.ndarray) -> float | None:
    if not len(normal) or not len(attack):
        return None
    truth = np.r_[np.zeros(len(normal)), np.ones(len(attack))]
    return float(roc_auc_score(truth, np.r_[normal, attack]))


def evaluate(val: list, normal: list, attack: list, seq_len: int, alphas: list[float], record_alpha: float) -> dict:
    v, n, a = (np.concatenate([r[0] for r in part]) for part in (val, normal, attack))
    nl, al = (np.concatenate([r[1] for r in part]) for part in (normal, attack))
    out: dict = {
        "windows": {"val": len(v), "test_normal": len(n), "test_attack": len(a)},
        "padded_share": {"test_normal": float((nl < seq_len).mean()), "test_attack": float((al < seq_len).mean())},
        "window_auc": auc(n, a),
        "window_auc_full_only": auc(n[nl == seq_len], a[al == seq_len]),
        "window_auc_padded_only": auc(n[nl < seq_len], a[al < seq_len]),
        "trivial_window_auc_shortness": auc(-nl, -al),
        "alphas": {},
    }
    for alpha in alphas:
        tau = threshold_at(v, alpha)
        shares = [np.array([(r[0] > tau).mean() for r in part]) for part in (normal, attack)]
        out["alphas"][str(alpha)] = {
            "threshold": tau,
            "val_fpr": float((v > tau).mean()),
            "test_fpr": float((n > tau).mean()),
            "recall": float((a > tau).mean()),
            "records_alarmed_normal": float((shares[0] > 0).mean()),
            "records_alarmed_attack": float((shares[1] > 0).mean()),
            "record_auc_alarm_share": auc(*shares),
        }
    vmax, nmax, amax = (np.array([r[0].max() for r in part]) for part in (val, normal, attack))
    tau = threshold_at(vmax, record_alpha)
    out["records"] = {
        "count": {"val": len(vmax), "test_normal": len(nmax), "test_attack": len(amax)},
        "auc_max_score": auc(nmax, amax),
        "trivial_auc_window_count": auc(*(np.array([len(r[0]) for r in part]) for part in (normal, attack))),
        "alpha": record_alpha,
        "threshold": tau,
        "test_fpr": float((nmax > tau).mean()),
        "recall": float((amax > tau).mean()),
    }
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--service", required=True)
    p.add_argument("--dataset_root", required=True)
    p.add_argument("--models", nargs="+", required=True, metavar="LABEL=MODEL_DIR")
    p.add_argument("--alphas", type=float, nargs="+", default=[0.001, 0.01, 0.05])
    p.add_argument("--record_alpha", type=float, default=0.05)
    p.add_argument("--batch_size", type=int, default=512)
    p.add_argument("--out", required=True)
    args = p.parse_args()

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    val_files = list(recording_files(args.service, "val", args.dataset_root))
    normal_files, attack_files = test_recording_files(args.service, args.dataset_root)
    results = {}
    for item in args.models:
        label, model_dir = item.split("=", 1)
        model, checkpoint = load_model(args.service, device, model_dir)
        seq_len = checkpoint["seq_len"]
        val = score_files(model, checkpoint, val_files, checkpoint["train_args"]["seq_step"], device, args.batch_size)
        normal, attack = (
            score_files(model, checkpoint, files, seq_len, device, args.batch_size)
            for files in (normal_files, attack_files)
        )
        results[label] = {
            "per_thread": checkpoint.get("per_thread", False), "seq_len": seq_len,
            "epochs": checkpoint["epochs_trained"], "git_commit": checkpoint.get("git_commit"),
            **evaluate(val, normal, attack, seq_len, args.alphas, args.record_alpha),
        }
        print(label, json.dumps(results[label], indent=2), flush=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)


if __name__ == "__main__":
    main()
