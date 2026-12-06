"""Порівняння методів за Нейманом-Пірсоном на спільному потоці оцінок, як у LID-DS (hids-np-stream).

Відмінність від hids-np: вікна довжини --window (за замовчуванням 256) беруться не з окремих вікон моделі,
а зі спільного потоку покрокових оцінок запису, а мітка вікна — за подіями атакувального потоку (L2).

Потік оцінок (stream_mode):
- thread (модель B, як у LID-DS): кожен потік tid оцінюється окремо, паддингу немає; поки потік не набрав
  --min_context подій, оцінок немає, потік коротший за це випадає; контекст скидається між записами;
  оцінки всіх потоків зливаються у спільний потік у порядку строк файлу (= за часом) і над ним ріжуться вікна;
- record (модель A, без потоків): один потік на запис, оцінки по всій послідовності строк.
За замовчуванням режим береться з чекпоінта (per_thread -> thread, інакше record).

Покрокова оцінка: подія j оцінюється ковзною нарізкою довжини seq_len без паддингу; перші --min_context
подій послідовності оцінки не мають, а кожна далі оцінена подія має щонайменше --min_context попередніх
у своєму вікні моделі (нарізки перекриваються на min_context - 1 подій, ціль кожної події береться рівно раз).

Мітка вікна (L2): вікно атакувальне, якщо серед його оцінених подій є хоча б одна подія атакувального
потоку з {labels_dir}/<сервіс>/<запис>.npz (ключ — точні ts у нс і tid, див. experiments/lid_ds/label_attacker.py).
Вікна атакувальних записів без жодної такої події (--attack_windows_without_attacker):
- exclude (основний варіант): виключаються, ні в позитиви, ні в негативи;
- negative (сувора перевірка): рахуються негативами.
Кроки val-вікон — --val_step (за замовчуванням train_args.seq_step чекпоінта), test-вікна не перекриваються
(--test_step = --window). Решта протоколу — як у hids-np: поріг за val при фіксованому α, гіперпараметр
(q або p) за максимумом recall на calib, метрики на holdout, FPR записів.

Usage:
    hids-np-stream --config configs/<сценарій>.yaml --service <сценарій> --checkpoint <шлях>.pt
"""

import hashlib
import json
import logging
import os
from pathlib import Path

import numpy as np
import torch
from sklearn.metrics import roc_auc_score

from syscall_hids.cli.calibrate import data_fingerprint, load_or_compute_cache, sha256_file
from syscall_hids.cli.np_compare import (
    _check_np_args,
    _param,
    _pct,
    build_np_arg_parser,
    candidate_statistics,
    log_table,
    select_for_alpha,
    summary_table,
    write_results_csv,
)
from syscall_hids.data.layout import recording_files, test_recording_files
from syscall_hids.data.parsing import ParsedLine, parse_log_line
from syscall_hids.data.sequences import PAD_TARGET, encode_recording
from syscall_hids.modules.scoring import compute_step_scores
from syscall_hids.tools import resource_guard
from syscall_hids.tools.arg_parser_tools import check_args
from syscall_hids.tools.calibration import (
    build_methods,
    default_p_grid,
    metrics_from_confusion,
    record_metrics,
    split_recordings,
    step_ranks,
)
from syscall_hids.tools.checkpoint import checkpoint_features, load_model
from syscall_hids.tools.utils import get_git_commit

STREAM_CACHE_VERSION = 1
ATTACK_WINDOW_RULES = ("exclude", "negative")


def build_stream_arg_parser(description: str | None = None):
    parser = build_np_arg_parser(description=description)
    group = parser.add_argument_group("Stream")
    group.add_argument("--window", type=int, default=256, help="Window length over the common score stream")
    group.add_argument("--test_step", type=int, default=None, help="Test window step (default: --window, no overlap)")
    group.add_argument("--min_context", type=int, default=5,
                       help="Events a sequence must have before its first score (n-gram length of LID-DS)")
    group.add_argument("--stream_mode", choices=["auto", "thread", "record"], default="auto",
                       help="thread: one stream per tid, merged by time; record: one stream per recording; "
                            "auto: thread if the checkpoint was trained with per_thread, else record")
    group.add_argument("--labels_dir", type=str, default=None,
                       help="Attacker-event labels (default: {dataset_root}/labels)")
    group.add_argument("--attack_windows_without_attacker", choices=list(ATTACK_WINDOW_RULES), default="exclude",
                       help="Windows of attack recordings without an attacker event: exclude them or count them as negatives")
    return parser


def chunk_plan(n_events: int, seq_len: int, min_context: int) -> list[tuple[int, int, int]]:
    """Нарізка послідовності з n_events подій на вікна моделі без паддингу.

    Повертає (s, n_in, keep_from): входи — події s..s+n_in-1, цілі — події s+1..s+n_in; з цілей беруться
    j >= keep_from. Усі оцінені події — рівно j = min_context..n_events-1, по одному разу, і в кожної
    у вікні моделі не менше min_context попередніх подій. Останнє вікно притиснуте до кінця (як у make_sequences).
    """
    if not 1 <= min_context <= seq_len:
        raise ValueError(f"min_context must satisfy 1 <= min_context <= seq_len, got {min_context} and {seq_len}")
    last = n_events - 1  # індекс останньої цілі
    if last < min_context:
        return []
    plan: list[tuple[int, int, int]] = []
    s, scored = 0, min_context - 1  # scored — остання вже оцінена ціль
    while scored < last:
        if s + seq_len > last:
            s = max(0, last - seq_len)
        n_in = min(seq_len, last - s)
        plan.append((s, n_in, max(scored + 1, s + min_context)))
        scored = s + n_in
        s = scored - min_context + 1
    return plan


def score_sequences(
    model, seqs: list[np.ndarray], seq_len: int, min_context: int, device: torch.device, batch_size: int
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Покрокові NLL (float32, NaN без оцінки) і ранги (int32, 0 без оцінки) кожної послідовності.

    Вікна різної довжини групуються за довжиною; праве доповнення нулями лише вирівнює пакет (LSTM
    односпрямований, тож на оцінені позиції воно не впливає, а позиції доповнення не читаються).
    """
    out = [(np.full(len(r), np.nan, np.float32), np.zeros(len(r), np.int32)) for r in seqs]
    chunks = [(k, *c) for k, rows in enumerate(seqs) for c in chunk_plan(len(rows), seq_len, min_context)]
    order = sorted(range(len(chunks)), key=lambda i: chunks[i][2])  # за n_in
    with torch.no_grad():
        for b in range(0, len(order), batch_size):
            batch = [chunks[i] for i in order[b : b + batch_size]]
            t_max = max(c[2] for c in batch)
            n_feat = seqs[batch[0][0]].shape[1]
            x = np.zeros((len(batch), t_max, n_feat), dtype=np.int64)
            y = np.full((len(batch), t_max, 1), PAD_TARGET, dtype=np.int64)
            for i, (k, s, n_in, _) in enumerate(batch):
                x[i, :n_in] = seqs[k][s : s + n_in]
                y[i, :n_in, 0] = seqs[k][s + 1 : s + 1 + n_in, 0]
            logits = model(torch.from_numpy(x).to(device))
            y_t = torch.from_numpy(y).to(device)
            nll = compute_step_scores(logits, y_t).cpu().numpy().astype(np.float32)
            rank = step_ranks(logits, y_t[..., 0].clamp(min=0)).cpu().numpy()
            for i, (k, s, n_in, keep_from) in enumerate(batch):
                a = keep_from - s - 1  # локальний індекс першої взятої цілі
                out[k][0][keep_from : s + n_in + 1] = nll[i, a:n_in]
                out[k][1][keep_from : s + n_in + 1] = rank[i, a:n_in]
    return out


def read_recording_ns(path: str) -> tuple[list[ParsedLine], np.ndarray]:
    """Як data.parsing.read_recording (ті самі строки), плюс точні ts у нс: float-секунди ParsedLine їх округлюють."""
    lines: list[ParsedLine] = []
    ts_ns: list[int] = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for raw in f:
            parsed = parse_log_line(raw)
            if parsed is not None and parsed.syscall != "switch":
                lines.append(parsed)
                ts_ns.append(int(raw.split(" ", 1)[0]))
    return lines, np.asarray(ts_ns, dtype=np.int64)


def attacker_flags(lines: list[ParsedLine], ts_ns: np.ndarray, label_path: Path) -> tuple[np.ndarray, int]:
    """(подія атакувального потоку для кожної строки, кількість міток у файлі міток)."""
    with np.load(label_path) as z:
        keys = set(zip(z["ts"].tolist(), z["tid"].tolist()))
    flags = np.fromiter(
        ((t, line.tid) in keys for t, line in zip(ts_ns.tolist(), lines)), dtype=bool, count=len(lines)
    )
    return flags, len(keys)


def record_stream(
    model, checkpoint: dict, lines: list[ParsedLine], mode: str, min_context: int, device: torch.device, batch_size: int
) -> tuple[np.ndarray, np.ndarray]:
    """Оцінки подій запису в порядку строк: (nll, rank) для кожної строки, NaN / 0 без оцінки."""
    rows = encode_recording(checkpoint["vocabs"], lines, *checkpoint_features(checkpoint))
    if mode == "record":
        index = [np.arange(len(lines))]
    else:
        by_tid: dict[int, list[int]] = {}
        for i, line in enumerate(lines):
            if line.tid is None:
                raise ValueError("stream_mode=thread: line without tid=; re-convert the dataset with experiments/lid_ds/convert.py")
            by_tid.setdefault(line.tid, []).append(i)
        index = [np.asarray(v) for v in by_tid.values()]
    scored = score_sequences(model, [rows[i] for i in index], checkpoint["seq_len"], min_context, device, batch_size)
    nll = np.full(len(lines), np.nan, dtype=np.float32)
    rank = np.zeros(len(lines), dtype=np.int32)
    for idx, (n, r) in zip(index, scored):
        nll[idx], rank[idx] = n, r
    return nll, rank


def stream_windows(n: int, window: int, step: int) -> np.ndarray:
    """Індекси подій вікон [n_windows, window] у потоці з n подій; хвіст, що не вмістився, відкидається."""
    if n < window:
        return np.empty((0, window), dtype=np.int64)
    return np.arange(0, n - window + 1, step)[:, None] + np.arange(window)


def recording_windows_scores(
    model, checkpoint: dict, path: Path, step: int, args, mode: str, device: torch.device, label_path: Path | None
) -> dict | None:
    """Вікна спільного потоку одного запису: nll, rank, час кінця, кількість атакувальних подій; None без вікон."""
    lines, ts_ns = read_recording_ns(str(path))
    nll, rank = record_stream(model, checkpoint, lines, mode, args.min_context, device, args.batch_size)
    keep = np.isfinite(nll)
    idx = stream_windows(int(keep.sum()), args.window, step)
    if not len(idx):
        return None
    att = np.zeros(len(lines), dtype=bool)
    if label_path is not None:
        att, n_labels = attacker_flags(lines, ts_ns, label_path)
        matched = int(att.sum())
        if n_labels and matched < 0.99 * n_labels:
            logging.warning(f"{path.name}: {matched} of {n_labels} labelled attacker events found in the recording "
                            f"(labels and recording must come from the same conversion)")
    line_t = np.fromiter((line.timestamp for line in lines), dtype=np.float64, count=len(lines))
    nll_s, rank_s, att_s, t_s = nll[keep], rank[keep], att[keep], line_t[keep]
    return {
        "nll": nll_s[idx], "rank": rank_s[idx], "attackers": att_s[idx].sum(axis=1).astype(np.int32),
        "t_end": (t_s[idx[:, -1]] - line_t[0]).astype(np.float32),
    }


def compute_stream_cache(model, checkpoint: dict, args, mode: str, val_files, normal_files, abnormal_files,
                         labels_dir: Path, val_step: int, device: torch.device) -> dict[str, np.ndarray]:
    val_nll: list[np.ndarray] = []
    val_rank: list[np.ndarray] = []
    for i, path in enumerate(val_files):
        res = recording_windows_scores(model, checkpoint, path, val_step, args, mode, device, None)
        if res is not None:
            val_nll.append(res["nll"])
            val_rank.append(res["rank"])
        if (i + 1) % args.ram_check_every_n_recordings == 0:
            resource_guard.check_ram(f"{args.service}/val: after {i + 1} recordings")

    parts: dict[str, list[np.ndarray]] = {k: [] for k in ("nll", "rank", "attackers", "t_end", "rec_idx")}
    rec_files: list[str] = []
    rec_is_attack: list[bool] = []
    for is_attack, files in ((False, normal_files), (True, abnormal_files)):
        for i, path in enumerate(files):
            label_path = None
            if is_attack:
                label_path = labels_dir / args.service / f"{path.stem}.npz"
                if not label_path.exists():
                    raise FileNotFoundError(f"no attacker labels for {path.name}: {label_path}")
            res = recording_windows_scores(model, checkpoint, path, args.test_step or args.window, args, mode, device, label_path)
            if res is not None:
                for k in ("nll", "rank", "attackers", "t_end"):
                    parts[k].append(res[k])
                parts["rec_idx"].append(np.full(len(res["nll"]), len(rec_files), dtype=np.int32))
                rec_files.append(path.relative_to(args.dataset_root).as_posix())
                rec_is_attack.append(is_attack)
            if (i + 1) % args.ram_check_every_n_recordings == 0:
                resource_guard.check_ram(f"{args.service}/test: after {i + 1} recordings")

    if not val_nll or not parts["nll"]:
        raise ValueError(f"[{args.service}] val or test split has no windows of length {args.window} in the score stream")
    return {
        "val_nll": np.concatenate(val_nll), "val_rank": np.concatenate(val_rank),
        "test_nll": np.concatenate(parts["nll"]), "test_rank": np.concatenate(parts["rank"]),
        "test_attackers": np.concatenate(parts["attackers"]), "test_t_end": np.concatenate(parts["t_end"]),
        "test_rec_idx": np.concatenate(parts["rec_idx"]), "test_files": np.array(rec_files),
        "test_rec_is_attack": np.array(rec_is_attack, dtype=bool),
    }


def labels_fingerprint(files: list[Path], labels_dir: Path, service: str) -> str:
    h = hashlib.sha256()
    for path in files:
        label = labels_dir / service / f"{path.stem}.npz"
        h.update(path.name.encode())
        h.update(label.read_bytes() if label.exists() else b"-")
    return h.hexdigest()


def holdout_metrics_stream(scores: np.ndarray, tau: float, ctx: dict) -> dict:
    """Метрики вікон holdout при порозі τ і метрики записів: тривога атакувального запису — лише на атакувальному вікні."""
    mask, is_attack = ctx["holdout_mask"], ctx["is_attack"]
    alarm = scores > tau
    att, al = is_attack[mask], alarm[mask]
    tp, fp = int((al & att).sum()), int((al & ~att).sum())
    fn, tn = int(att.sum()) - tp, int((~att).sum()) - fp
    m = {k: float(v) for k, v in metrics_from_confusion(tp, fp, fn, tn, 1.0).items()
         if k in ("precision", "recall", "fpr", "f1")}
    hold = ctx["holdout_recs"]
    local = np.searchsorted(hold, ctx["rec_idx"][mask])  # hold відсортований
    alarmed = np.zeros(len(hold), dtype=bool)
    detected = np.zeros(len(hold), dtype=bool)
    np.logical_or.at(alarmed, local, al)
    np.logical_or.at(detected, local, al & att)
    rec_attack = ctx["rec_is_attack"][hold]
    rec = record_metrics(np.where(rec_attack, detected, alarmed), rec_attack, np.full(len(hold), np.nan))
    return {
        **m, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "roc_auc": float(roc_auc_score(att, scores[mask])),
        "record_fpr": rec["normal_alarmed"], "record_recall": rec["attack_detected"],
        "n_normal_records": rec["n_normal_records"], "n_attack_records": rec["n_attack_records"],
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = build_stream_arg_parser(description=__doc__)
    args = parser.parse_args()
    _check_np_args(parser, args)
    if args.window < 2 or args.min_context < 1:
        parser.error("--window must be >= 2 and --min_context >= 1")
    args, input_log_messages = check_args(args)
    for message, level in input_log_messages:
        logging.log(level, message)
    resource_guard.configure(
        args.ram_guard_enabled, args.ram_soft_limit_percent, args.ram_hard_limit_percent, args.ram_throttle_sleep_sec
    )
    out_dir = args.out_dir or os.path.join(args.work_dir, "np_stream", args.service)
    os.makedirs(out_dir, exist_ok=True)
    labels_dir = Path(args.labels_dir or os.path.join(args.dataset_root, "labels"))

    device = torch.device(args.device or ("cuda" if torch.cuda.is_available() else "cpu"))
    checkpoint_path = Path(args.checkpoint or os.path.join(args.model_dir, f"{args.service}.pt"))
    model, checkpoint = load_model(checkpoint_path.stem, device, str(checkpoint_path.parent))
    val_step = args.val_step or (checkpoint.get("train_args") or {}).get("seq_step")
    if val_step is None:
        parser.error("checkpoint has no train_args.seq_step: pass --val_step")
    if args.min_context > checkpoint["seq_len"]:
        parser.error(f"--min_context must not exceed the checkpoint seq_len ({checkpoint['seq_len']})")
    mode = args.stream_mode if args.stream_mode != "auto" else ("thread" if checkpoint.get("per_thread", False) else "record")
    logging.info(f"stream_mode={mode}, window={args.window}, min_context={args.min_context}, "
                 f"attack windows without attacker: {args.attack_windows_without_attacker}")

    val_files = recording_files(args.service, "val", args.dataset_root)
    normal_files, abnormal_files = test_recording_files(args.service, args.dataset_root)
    fingerprint = data_fingerprint(val_files + normal_files + abnormal_files, args.dataset_root)
    checkpoint_sha256 = sha256_file(str(checkpoint_path))
    cache_key = {
        "stream_cache_version": STREAM_CACHE_VERSION, "checkpoint_sha256": checkpoint_sha256, "mode": mode,
        "val_step": int(val_step), "window": args.window, "test_step": args.test_step or args.window,
        "min_context": args.min_context, "data_fingerprint": fingerprint,
        "labels_fingerprint": labels_fingerprint(abnormal_files, labels_dir, args.service),
    }
    cache_path = os.path.join(out_dir, f"stream_cache_{args.service}.npz")
    if args.no_cache and os.path.exists(cache_path):
        os.remove(cache_path)
    cache, from_cache = load_or_compute_cache(
        cache_path, cache_key,
        lambda: compute_stream_cache(model, checkpoint, args, mode, val_files, normal_files, abnormal_files,
                                     labels_dir, val_step, device),
    )
    logging.info(f"Stream windows {'loaded from cache' if from_cache else 'computed and cached'}: {cache_path}")

    rec_is_attack, rec_idx = cache["test_rec_is_attack"], cache["test_rec_idx"]
    window_has_attacker = cache["test_attackers"] > 0
    # вікно атакувального запису без атакувальних подій: exclude — прибирається, negative — лишається негативом
    unlabelled = rec_is_attack[rec_idx] & ~window_has_attacker
    keep = ~unlabelled if args.attack_windows_without_attacker == "exclude" else np.ones(len(rec_idx), dtype=bool)
    is_attack = (rec_is_attack[rec_idx] & window_has_attacker)[keep]
    rec_idx_kept = rec_idx[keep]
    counts = {
        "test_windows_total": int(len(rec_idx)), "test_windows_kept": int(keep.sum()),
        "attack_windows": int(is_attack.sum()),
        "attack_record_windows_without_attacker": int(unlabelled.sum()),
        "normal_windows": int((~rec_is_attack[rec_idx]).sum()), "val_windows": int(len(cache["val_nll"])),
    }
    logging.info("windows: " + ", ".join(f"{k}={v}" for k, v in counts.items()))

    calib_recs, holdout_recs = split_recordings(rec_is_attack, args.calib_fraction, args.split_seed)
    calib_mask = np.isin(rec_idx_kept, calib_recs)
    holdout_mask = ~calib_mask
    if not is_attack[calib_mask].any():
        raise SystemExit("calib has no attack windows: recall cannot be maximized")
    if is_attack[holdout_mask].all() or not is_attack[holdout_mask].any():
        raise SystemExit("holdout has only one window class: need at least 2 normal and 2 abnormal recordings")
    ctx = {"is_attack": is_attack, "rec_idx": rec_idx_kept, "holdout_mask": holdout_mask,
           "holdout_recs": holdout_recs, "rec_is_attack": rec_is_attack}
    calib_attack = calib_mask & is_attack

    steps = {"nll": (cache["val_nll"], cache["test_nll"][keep]), "rank": (cache["val_rank"], cache["test_rank"][keep])}
    q_rows: list = list(args.q_grid) + (["mean"] if args.include_mean else [])
    step_p_rows = [float(p) for p in (default_p_grid() if args.step_p_grid is None else sorted(args.step_p_grid))]
    alphas = sorted(set(args.alphas))
    rows: list[dict] = []
    for method in build_methods(args.methods):
        val_steps, test_steps = steps[method.step_key]
        candidates = list(candidate_statistics(
            method, val_steps, test_steps, q_rows if method.family == "quantile" else step_p_rows))
        for alpha in alphas:
            sel = select_for_alpha(candidates, alpha, calib_attack)
            hold = holdout_metrics_stream(sel["test_scores"], sel["tau"], ctx)
            row = {"service": args.service, "method": method.name, "alpha": alpha,
                   **_param(method, sel["value"], sel["tau"]),
                   "tau": sel["tau"], "alpha_val": sel["alpha_val"], "calib_recall": sel["calib_recall"], **hold}
            rows.append(row)
            logging.info(
                f"[{method.name} α={_pct(alpha)}] {row['param']}={row['value']} {row['derived']} τ={row['tau']:.4f} "
                f"α'(val)={row['alpha_val']:.4%} | holdout: recall={row['recall']:.3f} precision={row['precision']:.3f} "
                f"F1={row['f1']:.3f} FPR={row['fpr']:.4f} ROC-AUC={row['roc_auc']:.3f} "
                f"record FPR={row['record_fpr']:.3f} record recall={row['record_recall']:.3f}"
            )

    write_results_csv(os.path.join(out_dir, "np_results.csv"), rows)
    header, table = summary_table(rows, alphas, args.auc_alpha)
    with open(os.path.join(out_dir, "np_meta.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "service": args.service, "checkpoint": {"path": str(checkpoint_path), "sha256": checkpoint_sha256},
            "git_commit": get_git_commit(), "data_fingerprint": fingerprint, "cache": cache_path, "stream_mode": mode,
            "window": args.window, "test_step": args.test_step or args.window, "min_context": args.min_context,
            "val_step": int(val_step), "seq_len": int(checkpoint["seq_len"]),
            "attack_windows_without_attacker": args.attack_windows_without_attacker, "counts": counts,
            "alphas": alphas, "auc_alpha": args.auc_alpha, "split_seed": args.split_seed,
            "calib_fraction": args.calib_fraction, "q_grid": q_rows, "step_p_grid": step_p_rows,
            "split": {"calib": [str(cache["test_files"][r]) for r in calib_recs],
                      "holdout": [str(cache["test_files"][r]) for r in holdout_recs]},
        }, fh, indent=2, ensure_ascii=False)

    logging.info(f"\n[{args.service}] Neyman-Pearson on the score stream ({mode}), holdout, fixed window alpha on val")
    log_table(header, table)
    logging.info(f"Results: {out_dir}")


if __name__ == "__main__":
    main()
