# HIDS: LSTM-детектор аномалий системных вызовов Linux

Дипломный проект. Host-based IDS: LSTM обучается только на нормальном поведении и предсказывает следующий syscall; аномалия = высокий NLL. Живой сбор трасс из Docker-контейнера через eBPF/BCC. Основной датасет: LID-DS 2021 (сценарии Apache Tomcat CVE).

## Язык
- Отвечай мне на русском.
- Комментарии в коде и docstring пиши на украинском.
- Тексты для диплома: сжатая, фактическая научная украинская проза без markdown-разметки (текст потом переформатируется другим инструментом). В блок-схемах только описательный текст, без имён переменных и ссылок на код.
- Усі підписи на графіках (заголовки, осі, легенди) — українською; назви метрик латиницею.

## Структура
Идёт переезд в пакет `syscall_hids` по образцу mace-torch. План, целевая структура и этапы: `docs/RESTRUCTURE.md`. Работая над реструктуризацией, сначала прочитай этот файл и делай только текущий этап.

Раскладка (после этапа 3):
- `configs/*.yaml`: конфиги экспериментов (`configs/php_cwe_434.yaml`). Ключи = имена аргументов `hids-train`. Передаются через `--config`; приоритет CLI > YAML > умолчание парсера. Глобального модуля `config` нет: параметры идут явно (`args` в `tools/` и `cli/`, конкретные значения в `data/`).
- `syscall_hids/tools/arg_parser.py`: парсеры (`build_default_arg_parser` для обучения, отдельные для `hids-eval` / `hids-detect`, которые игнорируют лишние ключи YAML). `arg_parser_tools.py`: `check_args` (пути из `--work_dir`, проверки диапазонов), `save_config_yaml`.
- `syscall_hids/data/`: `format.py` (константы формата строки трассы), `parsing.py` (`ParsedLine`, `read_recording`), `layout.py` (раскладка и имена подпапок сплитов, `list_services`), `vocab.py` (словари), `sequences.py` (`encode_*`, `make_sequences`, `build_normal_sequences` / `build_test_sequences`), `datasets.py` (`SequenceDataset`, `TestSequenceDataset`).
- `syscall_hids/modules/`: `models.py` (`SyscallLSTM`, `ModelHParams`, `ARCHITECTURE_VERSION`), `scoring.py` (NLL на шаг, агрегация окна).
- `syscall_hids/tools/`: `train.py` (`train_one_service`, чекпоинты), `evaluation.py` (метрики, калибровка порога, `quick_test_evaluation`), `checkpoint.py` (`load_model`, `checkpoint_features`), `visualization.py` (в т.ч. `plot_from_results` — кривые из JSONL), `resource_guard.py` (`configure` — единственное модульное состояние), `utils.py` (`setup_logger`, `MetricsLogger`, `set_seeds`, `get_git_commit`).
- `syscall_hids/collectors/`: `ebpf.py` (`EbpfSession`, `Collector`, `RealTimeCollector`), `sudo.py`.
- `syscall_hids/cli/`: точки входа `run_train.py` (`hids-train`), `eval_recordings.py` (`hids-eval`), `detect_live.py` (`hids-detect`, живая детекция поверх eBPF), `plot_train.py` (`hids-plot-train`).
- Логи и метрики `hids-train` (как в mace): на пути обучения только корневой `logging`, без `print`. `{log_dir}/{name}_run-{seed}.log` (уровень `--log_level`) и `..._debug.log` (всё, включая `Configuration:` и git-коммит); `{results_dir}/{name}_{сервис}_run-{seed}_train.txt` — JSONL с записями `opt` (каждый шаг), `eval`, `test`, `threshold`, `ram`. По умолчанию `log_dir={work_dir}/logs`, `results_dir={work_dir}/results`; при `--restart_latest true` файлы дописываются. `hids-eval` и `hids-detect` выводят в консоль.
- `tests/`: регрессия инференса и мини-обучения против кода до переезда (`tests/golden/`, подробности в `tests/README.md`), тесты разбора аргументов и `hids-eval`.
- `experiments/lid_ds/convert.py`: самостоятельный конвертер LID-DS 2021 в нативный формат (stdlib, без импорта проекта). Логику, специфичную для LID-DS, держать только там. Подробности в `experiments/lid_ds/README.MD`.

## Текущая архитектура (стабильна, не менять без явной просьбы)
- Одна выходная голова: предсказание следующего syscall. Голова предсказания процесса удалена навсегда (AUC идентичен до 4 знака); `USE_PROCESS_HEAD` не возвращать.
- Конкретные значения гиперпараметров здесь не записываются: они только в значениях по умолчанию парсера и в `configs/*.yaml` (размерности, число слоёв, длина и шаг окна, агрегация, перцентиль порога).
- Входные эмбеддинги: четыре признака (syscall, process, direction, arg_count), конкатенируются и идут в многослойный LSTM.
- Скоринг: NLL настоящего следующего syscall на каждом шаге, затем агрегация шагов в оценку окна (`window_agg`). Top-k удалён.
- Порог: перцентиль оконных оценок на validation split.
- Чекпоинт: `ModelHParams.from_checkpoint` делает прямой `cls(**checkpoint["hparams"])` без fallback и shim'ов обратной совместимости.

## Инварианты и известные нюансы
- `ARCHITECTURE_VERSION` живёт в `syscall_hids/modules/models.py`, это маркер структуры `state_dict`, а не гиперпараметр. Инкрементировать только при изменении структуры `state_dict`.
- `encode_tail()` в `syscall_hids/cli/detect_live.py` локальный намеренно. Переносить его только на этапе 4 плана (AnomalyDetector).
- Разметка ground truth на уровне окна/времени, не всего файла: whole-file labeling уже однажды обрушил AUC до ~0.66.
- Высокий NLL в realtime после остановки трафика: это idle/keepalive паттерны, отсутствующие в train, а не баг.
- Память: последовательности только numpy `int16`, тестовая оценка потоковая по записям. Не возвращать списки Python int и не грузить весь test в память.
- Изменение формата eBPF-события (`event_t` / `Event` / `Collector`) требует синхронного обновления индексов колонок в `syscall_hids/data/format.py`.
- `hids-eval` / `hids-detect` берут `seq_len`, агрегацию окна, порог, словари и признаки из чекпоинта, а не из конфига.

## Как работать с кодом
- Минимальный scope: меняй только то, о чём я прямо попросил. Не трогай соседние файлы и не делай попутный рефакторинг. Если считаешь, что нужно больше, сначала спроси.
- Новую функциональность, которая усложнила бы ядро, выноси в отдельный самостоятельный скрипт.
- Мёртвый код удаляй (неиспользуемые импорты, константы, fallback-ветки), а не прячь за флагами.
- После правок кратко перечисли: что изменено (файл, функция) и что намеренно не тронуто.
- В сообщения коммитов и описания PR не добавляй `Co-Authored-By: Claude` и прочую атрибуцию Claude.
- eBPF-код требует root. Не запускай `sudo`, eBPF-сбор и `hids-detect` сам: дай мне команду, я запущу.
- Не читай целиком сырые трассы LID-DS: они огромные. Если нужен формат, смотри `head` одного файла.

## Команды
<!-- заполни под себя -->
- Установка: `pip install -e .[dev]`
- Конвертация LID-DS: `python experiments/lid_ds/convert.py LID-DS_DATASET/<сценарий>.zip --out ./DATASET_LIDDS --balance-test`
- Обучение: `hids-train --config configs/php_cwe_434.yaml`
- Обучение с переопределением: `hids-train --config configs/php_cwe_434.yaml --lr 5e-4 --max_num_epochs 20 --work_dir runs/lr5e-4`
- Все параметры и умолчания: `hids-train --help`
- Повтор запуска: `hids-train --config {model_dir}/<сценарий>_config.yaml` (итоговая конфигурация пишется рядом с моделью и в чекпоинт, ключ `train_args`)
- Оффлайн-оценка: `hids-eval --config configs/php_cwe_434.yaml --service <сценарий> --log <файл.sc>` или `--eval-test-split`
- Калибровка и сравнение методов (calib/holdout по записям, общий бутстреп, кеш NLL, рангов и времени окон): `hids-calibrate --config configs/php_cwe_434.yaml --service <сценарий> [--methods nll topk run_nll run_rank] [--objective fbeta youden mcc gmean eer cost recall_at_fpr] [--max_fpr 0.05] [--beta 1] [--cost_fn 10 --cost_fp 1] [--write_checkpoint]`. Критерий по умолчанию F1 (`--beta 1`); `--beta 2 --objective fbeta` — прежний F2. Каждый критерий (и каждое `--max_fpr`, ограничение для любого критерия) — блок `{work_dir}/calibration/<сценарий>/<критерий>/`: `<метод>/` (`calibration.json`, `grid.csv`, тепловая карта, `pr_curve_holdout.png`) и `comparison/` (`comparison.json` с тривиальными детекторами, `baseline`, `threshold_free` pAUC@0.05, `f{β}_comparison.png`, PR, ROC). В корне: `comparison.csv` (полный набор метрик на каждую пару метод × критерий), `operating_points_roc.png`, `criteria_comparison.png`, `recall_at_fpr.png`. `degenerate` — точка не лучше тривиальных детекторов («тревога на все окна» / «нет тревог») больше чем на `--degenerate_margin` или FPR(calib) > 0.5. `--write_checkpoint` пишет только `nll` первого блока: копия модели `{model_dir}/<сценарий>_f2.pt`, оценка копии: `hids-eval --service <сценарий> --checkpoint {model_dir}/<сценарий>_f2.pt --eval-test-split`
- Потоки как в LID-DS (окно над общим потоком оценок, метки L2 из `DATASET_LIDDS/labels`, `experiments/lid_ds/label_attacker.py`): модель B — `hids-train --config configs/<сценарий>.yaml --per_thread true --pad_short_threads false --work_dir runs/<сценарий>_B`, модель A (без потоков) — то же без этих флагов, `--work_dir runs/<сценарий>_A`. Оценка обеих одним кодом: `hids-np-stream --config configs/<сценарий>.yaml --service <сценарий> --checkpoint runs/<сценарий>_B/models/<сценарий>.pt --window 256 [--attack_windows_without_attacker exclude|negative]`; режим потока (thread/record) берётся из чекпоинта, кеш — `{work_dir}/np_stream/<сценарий>/`
- Кривые обучения из файла метрик: `hids-plot-train --results results/hids_<сценарий>_run-123_train.txt [--out curves.png]`
- Realtime (root): `sudo hids-detect --service <сценарий> --container <контейнер>`
- Тесты: `pytest tests/`
Расчёты на Colab — только по docs/COLAB.md.