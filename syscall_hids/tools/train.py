import logging
import os
import time

import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

from syscall_hids.data.datasets import SequenceDataset, TestSequenceDataset
from syscall_hids.data.sequences import PAD_TARGET, build_normal_sequences, build_test_sequences
from syscall_hids.data.vocab import build_vocab
from syscall_hids.modules.models import ARCHITECTURE_VERSION, ModelHParams, SyscallLSTM
from syscall_hids.tools import resource_guard
from syscall_hids.tools.arg_parser_tools import save_config_yaml
from syscall_hids.tools.evaluation import calibrate_and_evaluate, evaluate_metrics
from syscall_hids.tools.utils import MetricsLogger, features_tag
from syscall_hids.tools.visualization import plot_training_curves

def load_resume_checkpoint(
    service_name: str, checkpoint_path: str, vocab_sizes: dict[str, int], device: torch.device, args
) -> dict | None:
    if not args.restart_latest:
        return None

    if not os.path.exists(checkpoint_path):
        logging.warning(f"[{service_name}] restart_latest=True, but checkpoint {checkpoint_path} not found, training from scratch")
        return None

    checkpoint = torch.load(checkpoint_path, map_location=device)

    if checkpoint["architecture_version"] != ARCHITECTURE_VERSION:
        logging.warning(
            f"[{service_name}] WARNING: checkpoint has architecture version {checkpoint['architecture_version']!r}, "
            f"current code has {ARCHITECTURE_VERSION}: cannot resume, starting from scratch."
        )
        return None

    if checkpoint["vocab_sizes"] != vocab_sizes:
        logging.warning(
            f"[{service_name}] WARNING: vocab_sizes in checkpoint {checkpoint['vocab_sizes']} "
            f"do not match the current {vocab_sizes}: cannot resume, starting from scratch."
        )
        return None

    if checkpoint.get("per_thread", False) != args.per_thread:
        logging.warning(
            f"[{service_name}] WARNING: checkpoint per_thread differs from the arguments: "
            f"cannot resume, starting from scratch."
        )
        return None

    checkpoint_hparams = ModelHParams.from_checkpoint(checkpoint)
    if list(checkpoint_hparams.features) != args.features:
        logging.warning(
            f"[{service_name}] WARNING: features in checkpoint {list(checkpoint_hparams.features)} do not match "
            f"the arguments {args.features}: cannot resume, starting from scratch."
        )
        return None

    if checkpoint_hparams != ModelHParams.from_args(args):
        logging.warning(
            f"[{service_name}] checkpoint hyperparameters differ from the arguments: "
            f"using the architecture from the checkpoint: {checkpoint_hparams}"
        )

    return checkpoint


def build_checkpoint(
    service_name: str,
    model: SyscallLSTM,
    optimizer: torch.optim.Optimizer,
    vocabs: dict,
    vocab_sizes: dict,
    epochs_trained: int,
    threshold: float | None,
    args,
    git_commit: str | None = None,
) -> dict:
    return {
        "architecture_version": ARCHITECTURE_VERSION,
        "model_state": model.state_dict(),
        "optimizer_state": optimizer.state_dict(),
        "epochs_trained": epochs_trained,
        "vocabs": vocabs,
        "vocab_sizes": vocab_sizes,
        "feature_order": model.feature_order,
        "hparams": model.hparams.to_dict(),
        "seq_len": args.seq_len,
        "per_thread": args.per_thread,
        "window_agg": args.window_agg,
        "window_agg_quantile": args.window_agg_quantile,
        "threshold": threshold,
        "service_name": service_name,
        "train_args": vars(args),  # final run configuration (after check_args)
        "git_commit": git_commit,
    }


def save_epoch_checkpoint(
    service_name: str,
    epoch_num: int,
    model: SyscallLSTM,
    optimizer: torch.optim.Optimizer,
    vocabs: dict,
    vocab_sizes: dict,
    threshold: float | None,
    args,
    git_commit: str | None = None,
) -> str:
    service_ckpt_dir = os.path.join(args.checkpoints_dir, service_name)
    os.makedirs(service_ckpt_dir, exist_ok=True)
    path = os.path.join(service_ckpt_dir, f"{service_name}_epoch_{epoch_num:03d}.pt")
    torch.save(
        build_checkpoint(service_name, model, optimizer, vocabs, vocab_sizes, epoch_num, threshold, args, git_commit),
        path,
    )
    return path


class PlateauController:
    """Зниження lr на плато val loss і рання зупинка.

    Плато — епохи без зменшення val loss відносно найкращого значення. Після lr_patience епох плато
    lr один раз множиться на lr_factor; далі після early_stop_patience епох плато навчання зупиняється.
    Без lr_patience відразу діє лише рання зупинка. Запам'ятовує епоху з найменшим val loss.
    """

    def __init__(self, args, start_epoch: int, lr_reduced: bool):
        self.lr_patience = args.lr_patience
        self.lr_factor = args.lr_factor
        self.early_stop_patience = args.early_stop_patience
        self.lr_reduced = lr_reduced or self.lr_patience is None
        self.best_loss = float("inf")
        self.best_epoch: int | None = None
        self.plateau_start = start_epoch  # епоха, від якої рахується поточне плато

    def step(self, epoch_num: int, val_loss: float, optimizer: torch.optim.Optimizer) -> bool:
        """Обробляє val loss епохи; повертає True, якщо навчання треба зупинити."""
        if val_loss < self.best_loss:
            self.best_loss, self.best_epoch = val_loss, epoch_num
            self.plateau_start = epoch_num
            return False
        plateau = epoch_num - self.plateau_start
        if not self.lr_reduced:
            if plateau >= self.lr_patience:
                for group in optimizer.param_groups:
                    group["lr"] *= self.lr_factor
                self.lr_reduced = True
                self.plateau_start = epoch_num  # плато після зниження рахується заново
                logging.info(
                    f"Epoch {epoch_num}: val loss plateau for {plateau} epochs, "
                    f"lr reduced to {optimizer.param_groups[0]['lr']:.3g}"
                )
            return False
        if self.early_stop_patience is not None and plateau >= self.early_stop_patience:
            logging.info(
                f"Epoch {epoch_num}: val loss plateau for {plateau} epochs, early stopping "
                f"(best val loss {self.best_loss:.4f} at epoch {self.best_epoch})"
            )
            return True
        return False


def _log_threshold(metrics_logger: MetricsLogger, epoch: int, threshold: float, args) -> None:
    metrics_logger.log({
        "mode": "threshold", "epoch": epoch, "threshold": threshold, "percentile": args.threshold_percentile,
        "window_agg": args.window_agg, "window_agg_quantile": args.window_agg_quantile,
    })


def train_one_service(service_name: str, device: torch.device, args, git_commit: str | None = None) -> None:
    metrics_logger = MetricsLogger(
        args.results_dir, f"{args.name}_{features_tag(args.features)}_{service_name}_run-{args.seed}_train",
        append=args.restart_latest,
    )

    logging.info("===========LOADING INPUT DATA===========")
    logging.info(f"\n=== Service: {service_name} ===")
    logging.info(f"features: {'+'.join(args.features)}")
    logging.info(f"per_thread: {args.per_thread}")

    vocabs = build_vocab(service_name, args.dataset_root, args.vocab_dir, use_cache=not args.force_rebuild_vocab)
    vocab_sizes = {name: len(vocab) for name, vocab in vocabs.items()}
    if "arg_count" in args.features:
        vocab_sizes["arg_count"] = args.arg_count_buckets
    logging.info(f"vocab_sizes={vocab_sizes}")

    data_kwargs = dict(
        dataset_root=args.dataset_root,
        features=args.features,
        arg_count_buckets=args.arg_count_buckets,
        ram_check_every_n_recordings=args.ram_check_every_n_recordings,
        per_thread=args.per_thread,
        pad_short_threads=args.pad_short_threads,
    )
    X_train, y_train = build_normal_sequences(service_name, vocabs, "train", args.seq_len, args.seq_step, **data_kwargs)
    X_val, y_val = build_normal_sequences(service_name, vocabs, "val", args.seq_len, args.seq_step, **data_kwargs)
    logging.info(f"train sequences: {len(X_train)}  val sequences: {len(X_val)}")

    if len(X_train) == 0 or len(X_val) == 0:
        logging.warning(f"[{service_name}] not enough data in train/val, skipping")
        return

    train_loader = DataLoader(SequenceDataset(X_train, y_train), batch_size=args.batch_size, shuffle=True)
    val_loader = DataLoader(SequenceDataset(X_val, y_val), batch_size=args.batch_size, shuffle=False)

    X_test, y_test, window_is_attack = build_test_sequences(service_name, vocabs, args.seq_len, args.seq_len, **data_kwargs)
    test_loader: DataLoader | None = None
    if len(X_test):
        test_loader = DataLoader(
            TestSequenceDataset(X_test, y_test, window_is_attack),
            batch_size=args.batch_size, shuffle=False,
        )
        logging.info(
            f"test windows: {len(X_test)}, of which attack: {int(window_is_attack.sum())} "
            f"({window_is_attack.mean():.1%})"
        )
    else:
        logging.warning(f"[{service_name}] test split is empty, diagnostics evaluation unavailable")

    checkpoint_path = os.path.join(args.model_dir, f"{service_name}.pt")

    resume_checkpoint = load_resume_checkpoint(service_name, checkpoint_path, vocab_sizes, device, args)
    hparams = (
        ModelHParams.from_checkpoint(resume_checkpoint)
        if resume_checkpoint is not None
        else ModelHParams.from_args(args)
    )

    model = SyscallLSTM(vocab_sizes, hparams=hparams).to(device)
    logging.info("===========MODEL DETAILS===========")
    logging.info(f"hparams: {hparams}")
    logging.info(f"ARCHITECTURE_VERSION: {ARCHITECTURE_VERSION}")
    logging.info(f"Number of trainable parameters: {sum(p.numel() for p in model.parameters() if p.requires_grad)}")

    optimizer = torch.optim.Adam(model.parameters(), lr=args.lr)
    logging.info("===========OPTIMIZER INFORMATION===========")
    logging.info(f"Optimizer: Adam, lr={args.lr}")
    logging.info(f"batch_size={args.batch_size}, max_num_epochs={args.max_num_epochs}, steps per epoch: {len(train_loader)}")

    start_epoch = 0
    if resume_checkpoint is not None:
        model.load_state_dict(resume_checkpoint["model_state"])
        if "optimizer_state" in resume_checkpoint:
            optimizer.load_state_dict(resume_checkpoint["optimizer_state"])
        start_epoch = resume_checkpoint["epochs_trained"]
        logging.info(f"[{service_name}] resuming from epoch {start_epoch + 1} (checkpoint: {checkpoint_path})")

    if start_epoch >= args.max_num_epochs:
        logging.warning(
            f"[{service_name}] checkpoint already trained for {start_epoch} epochs >= max_num_epochs={args.max_num_epochs}: "
            f"increase --max_num_epochs to continue training."
        )

    plateau: PlateauController | None = None
    if args.lr_patience is not None or args.early_stop_patience is not None:
        # при відновленні lr з optimizer_state уже знижений, якщо менший за args.lr
        plateau = PlateauController(args, start_epoch, lr_reduced=optimizer.param_groups[0]["lr"] < args.lr)
        logging.info(
            f"Plateau: lr_patience={args.lr_patience}, lr_factor={args.lr_factor}, "
            f"early_stop_patience={args.early_stop_patience}, lr already reduced: {plateau.lr_reduced}"
        )

    threshold: float | None = None
    test_metrics: dict | None = None
    history: dict[str, list[float]] = {
        "epoch": [],
        "train_loss_syscall": [], "val_loss_syscall": [],
        "train_precision_syscall": [], "val_precision_syscall": [],
    }

    logging.info("===========TRAINING===========")
    step = start_epoch * len(train_loader)
    last_epoch_num = start_epoch
    for epoch in range(start_epoch, args.max_num_epochs):
        epoch_num = epoch + 1
        last_epoch_num = epoch_num
        stop = False
        epoch_start = time.perf_counter()
        model.train()
        total_loss = 0.0
        for x, y in train_loader:
            x, y = x.to(device), y.to(device)
            optimizer.zero_grad()
            logits_syscall = model(x)
            loss = F.cross_entropy(
                logits_syscall.reshape(-1, logits_syscall.size(-1)), y[..., 0].reshape(-1), ignore_index=PAD_TARGET
            )
            loss.backward()
            optimizer.step()
            loss_value = loss.item()
            total_loss += loss_value
            step += 1
            metrics_logger.log({
                "mode": "opt", "epoch": epoch_num, "step": step, "loss": loss_value,
                "lr": optimizer.param_groups[0]["lr"],
            })

        running_train_loss = total_loss / len(train_loader)
        is_last_epoch = epoch == args.max_num_epochs - 1
        is_metrics_epoch = (epoch_num % args.metrics_eval_every_n_epochs == 0) or is_last_epoch

        if is_metrics_epoch:
            train_metrics = evaluate_metrics(
                model, train_loader, device, vocab_sizes["syscall"],
                max_batches=args.train_metrics_max_batches,
            )
            val_metrics = evaluate_metrics(model, val_loader, device, vocab_sizes["syscall"])
            epoch_time = time.perf_counter() - epoch_start

            logging.debug(
                f"[{service_name}] epoch {epoch_num}/{args.max_num_epochs}; current training loss = {running_train_loss:.4f}\n"
                f"  Train: Loss = {train_metrics['loss_syscall']:.4f} "
                f"Precision = {train_metrics['precision_syscall']:.3f}\n"
                f"  Validation: Loss = {val_metrics['loss_syscall']:.4f} "
                f"Precision = {val_metrics['precision_syscall']:.3f}"
            )
            logging.info(
                f"Epoch {epoch_num}/{args.max_num_epochs}: train_loss={running_train_loss:.4f}, "
                f"val_nll={val_metrics['loss_syscall']:.4f}, macro_precision={val_metrics['precision_syscall']:.3f}, "
                f"time={epoch_time:.1f}s"
            )
            for split, split_metrics in (("train", train_metrics), ("val", val_metrics)):
                metrics_logger.log({
                    "mode": "eval", "epoch": epoch_num, "split": split,
                    "loss": split_metrics["loss_syscall"], "perplexity": split_metrics["perplexity_syscall"],
                    "precision": split_metrics["precision_syscall"], "time": epoch_time,
                })

            history["epoch"].append(epoch_num)
            history["train_loss_syscall"].append(train_metrics["loss_syscall"])
            history["val_loss_syscall"].append(val_metrics["loss_syscall"])
            history["train_precision_syscall"].append(train_metrics["precision_syscall"])
            history["val_precision_syscall"].append(val_metrics["precision_syscall"])
            if plateau is not None:
                stop = plateau.step(epoch_num, val_metrics["loss_syscall"], optimizer)
        else:
            epoch_time = time.perf_counter() - epoch_start
            logging.debug(
                f"[{service_name}] epoch {epoch_num}/{args.max_num_epochs}   "
                f"current training loss = {running_train_loss:.4f}"
            )
            logging.info(
                f"Epoch {epoch_num}/{args.max_num_epochs}: train_loss={running_train_loss:.4f}, time={epoch_time:.1f}s"
            )

        resource_guard.check_ram(f"{service_name}: end of epoch {epoch_num}")
        metrics_logger.log({
            "mode": "ram", "epoch": epoch_num,
            "rss_gb": resource_guard.process_rss_gb(), "ram_percent": resource_guard.ram_usage_percent(),
        })

        if args.eval_test_every_epoch or is_last_epoch:
            # the last epoch is the final model, so its ROC curve is also saved as "final"
            roc_tags = (f"epoch{epoch_num:03d}",) + (("final",) if is_last_epoch else ())
            threshold, test_metrics = calibrate_and_evaluate(
                service_name, model, val_loader, test_loader, device, roc_tags, args,
                epoch_label=f"epoch {epoch_num}/{args.max_num_epochs}",
            )
            _log_threshold(metrics_logger, epoch_num, threshold, args)
            if test_metrics is not None:
                metrics_logger.log({"mode": "test", "epoch": epoch_num, **test_metrics})

        ckpt_path = save_epoch_checkpoint(
            service_name, epoch_num, model, optimizer,
            vocabs, vocab_sizes, threshold, args, git_commit,
        )
        logging.debug(f"[{service_name}] epoch {epoch_num} checkpoint saved to {ckpt_path}")
        if stop:
            break

    if history["epoch"]:
        plot_path = plot_training_curves(service_name, history, args.plots_dir)
        if plot_path:
            logging.info(f"[{service_name}] per-epoch metrics plot saved to {plot_path}")

    epochs_trained = max(start_epoch, last_epoch_num)
    if plateau is not None and plateau.best_epoch is not None and plateau.best_epoch != last_epoch_num:
        # фінальна модель — епоха з найменшим val loss; поріг і test перераховуються для неї
        best_path = os.path.join(args.checkpoints_dir, service_name, f"{service_name}_epoch_{plateau.best_epoch:03d}.pt")
        best_checkpoint = torch.load(best_path, map_location=device)
        model.load_state_dict(best_checkpoint["model_state"])
        optimizer.load_state_dict(best_checkpoint["optimizer_state"])
        epochs_trained = plateau.best_epoch
        threshold = None
        logging.info(
            f"[{service_name}] restored the epoch {plateau.best_epoch} checkpoint "
            f"with the lowest val loss {plateau.best_loss:.4f} ({best_path})"
        )
    if threshold is None:
        threshold, test_metrics = calibrate_and_evaluate(
            service_name, model, val_loader, test_loader, device, ("final",), args
        )
        _log_threshold(metrics_logger, epochs_trained, threshold, args)
        if test_metrics is not None:
            metrics_logger.log({"mode": "test", "epoch": epochs_trained, **test_metrics})

    os.makedirs(args.model_dir, exist_ok=True)
    torch.save(
        build_checkpoint(
            service_name, model, optimizer, vocabs, vocab_sizes,
            epochs_trained=epochs_trained,
            threshold=threshold,
            args=args,
            git_commit=git_commit,
        ),
        checkpoint_path,
    )

    logging.info("===========RESULTS===========")
    logging.info(f"[{service_name}] alert threshold: {threshold:.4f}")
    if test_metrics is not None:
        auc = "n/a" if test_metrics["auc"] is None else f"{test_metrics['auc']:.4f}"
        attack = test_metrics["attack"]
        logging.info(
            f"[{service_name}] test: ROC-AUC={auc}, accuracy={test_metrics['accuracy']:.3f}, "
            f"attack precision={attack['precision']:.3f} recall={attack['recall']:.3f} f1={attack['f1']:.3f}"
        )
    logging.info(f"[{service_name}] model saved to {checkpoint_path}")
    config_path = os.path.join(args.model_dir, f"{service_name}_config.yaml")
    save_config_yaml(args, config_path)
    logging.info(f"[{service_name}] run configuration saved to {config_path} (can be passed to --config)")
    logging.info(f"[{service_name}] JSONL metrics: {metrics_logger.path}")
