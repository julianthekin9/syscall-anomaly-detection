"""PlateauController: одноразове зниження lr на плато val loss і рання зупинка."""

from types import SimpleNamespace

import torch

from syscall_hids.tools.train import PlateauController


def _optimizer(lr: float = 1.0) -> torch.optim.Optimizer:
    return torch.optim.SGD([torch.nn.Parameter(torch.zeros(1))], lr=lr)


def _args(lr_patience, early_stop_patience, lr_factor=0.1):
    return SimpleNamespace(lr_patience=lr_patience, lr_factor=lr_factor, early_stop_patience=early_stop_patience)


def _run(controller, optimizer, losses):
    """Повертає номер епохи зупинки (або None)."""
    for epoch_num, loss in enumerate(losses, start=1):
        if controller.step(epoch_num, loss, optimizer):
            return epoch_num
    return None


def test_reduce_then_stop() -> None:
    optimizer = _optimizer()
    controller = PlateauController(_args(2, 2), start_epoch=0, lr_reduced=False)
    # найкраща епоха 2; плато 3,4 -> зниження lr на 4; плато 5,6 -> зупинка на 6
    stopped = _run(controller, optimizer, [1.0, 0.5, 0.6, 0.7, 0.8, 0.9, 0.1])
    assert stopped == 6
    assert optimizer.param_groups[0]["lr"] == 0.1
    assert (controller.best_epoch, controller.best_loss) == (2, 0.5)


def test_improvement_after_reduce_resets_plateau() -> None:
    optimizer = _optimizer()
    controller = PlateauController(_args(1, 2), start_epoch=0, lr_reduced=False)
    # зниження на 2; покращення на 3; плато 4,5 -> зупинка на 5; lr знижено лише раз
    stopped = _run(controller, optimizer, [1.0, 1.1, 0.9, 0.95, 0.95, 0.95])
    assert stopped == 5
    assert optimizer.param_groups[0]["lr"] == 0.1
    assert controller.best_epoch == 3


def test_early_stop_only() -> None:
    optimizer = _optimizer()
    controller = PlateauController(_args(None, 2), start_epoch=0, lr_reduced=False)
    assert _run(controller, optimizer, [1.0, 1.1, 1.2, 0.1]) == 3
    assert optimizer.param_groups[0]["lr"] == 1.0


def test_lr_reduce_only_never_stops() -> None:
    optimizer = _optimizer()
    controller = PlateauController(_args(1, None), start_epoch=0, lr_reduced=False)
    assert _run(controller, optimizer, [1.0] + [2.0] * 10) is None
    assert optimizer.param_groups[0]["lr"] == 0.1
