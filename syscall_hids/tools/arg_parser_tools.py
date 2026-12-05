"""Post-parse argument checking and completion (modelled on mace/tools/arg_parser_tools.py)."""

import logging
import os

import yaml

from syscall_hids.data.vocab import FEATURE_NAMES
from syscall_hids.tools.arg_parser import WINDOW_AGG_QUANTILE_DEFAULT


def check_args(args):
    """Derives paths from work_dir and checks consistency; does not change parameter meaning.

    Works with the hids-train, hids-eval and hids-detect parsers: handles only the fields present in args.
    Returns (args, log_messages), where log_messages are (message, logging level) pairs;
    out-of-range values raise ValueError.
    """
    log_messages: list[tuple[str, int]] = []

    if getattr(args, "model_dir", "") is None:
        args.model_dir = os.path.join(args.work_dir, "models")
    if getattr(args, "checkpoints_dir", "") is None:
        args.checkpoints_dir = os.path.join(args.model_dir, "checkpoints")
    if getattr(args, "plots_dir", "") is None:
        args.plots_dir = os.path.join(args.work_dir, "training_plots")
    if getattr(args, "vocab_dir", "") is None:
        args.vocab_dir = os.path.join(args.work_dir, "vocabs")
    if getattr(args, "log_dir", "") is None:
        args.log_dir = os.path.join(args.work_dir, "logs")
    if getattr(args, "results_dir", "") is None:
        args.results_dir = os.path.join(args.work_dir, "results")

    if hasattr(args, "window_agg_quantile") and not 0 < args.window_agg_quantile <= 1:
        raise ValueError(f"window_agg_quantile={args.window_agg_quantile}: must be 0 < window_agg_quantile <= 1")
    if hasattr(args, "threshold_percentile") and not 0 < args.threshold_percentile <= 100:
        raise ValueError(f"threshold_percentile={args.threshold_percentile}: must be 0 < threshold_percentile <= 100")
    if hasattr(args, "seq_step") and not 0 < args.seq_step <= args.seq_len:
        raise ValueError(f"seq_step={args.seq_step}, seq_len={args.seq_len}: must be 0 < seq_step <= seq_len")
    for name in ("lr_patience", "early_stop_patience"):
        if getattr(args, name, None) is not None and getattr(args, name) < 1:
            raise ValueError(f"{name}={getattr(args, name)}: must be >= 1 or None")
    if hasattr(args, "lr_factor") and not 0 < args.lr_factor < 1:
        raise ValueError(f"lr_factor={args.lr_factor}: must be 0 < lr_factor < 1")
    if hasattr(args, "ram_soft_limit_percent") and not args.ram_soft_limit_percent < args.ram_hard_limit_percent:
        raise ValueError(
            f"ram_soft_limit_percent={args.ram_soft_limit_percent} must be less than "
            f"ram_hard_limit_percent={args.ram_hard_limit_percent}"
        )

    if getattr(args, "window_agg", None) == "max" and args.window_agg_quantile != WINDOW_AGG_QUANTILE_DEFAULT:
        log_messages.append((f"window_agg=max: window_agg_quantile={args.window_agg_quantile} is ignored", logging.WARNING))
    if hasattr(args, "features"):
        args.features = check_features(args.features)
        if "arg_count" not in args.features:
            log_messages.append(
                ("arg_count is not in features: embed_dim_arg_count and arg_count_buckets are not used", logging.WARNING)
            )

    return args, log_messages


def check_features(features) -> list[str]:
    """Перевіряє набір ознак і повертає його в канонічному порядку FEATURE_NAMES.

    features — список або вкладені списки з парсера (--features syscall,process / syscall process).
    """
    flat = [name for item in features for name in ([item] if isinstance(item, str) else item)]
    unknown = [name for name in flat if name not in FEATURE_NAMES]
    if unknown:
        raise ValueError(f"features: unknown feature(s) {unknown}, allowed: {FEATURE_NAMES}")
    duplicates = sorted({name for name in flat if flat.count(name) > 1})
    if duplicates:
        raise ValueError(f"features: duplicate feature(s) {duplicates}")
    if "syscall" not in flat:
        raise ValueError("features: syscall is required (it is also the prediction target)")
    return [name for name in FEATURE_NAMES if name in flat]


def save_config_yaml(args, path: str) -> None:
    """Final run configuration as YAML; the file can be passed back to --config."""
    values = {key: value for key, value in vars(args).items() if key != "config"}
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(values, f, sort_keys=False, allow_unicode=True)
