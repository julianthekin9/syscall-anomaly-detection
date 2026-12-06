"""Розмітка атакувальних подій LID-DS за IP контейнера атакуючого (метадані запису) і родинними зв'язками clone.

Читає сирі вкладені архіви <сценарій>.zip/<сценарій>/test/normal_and_attack/*.zip і для кожного запису
пише {out}/<сценарій>/<запис>.npz (ts і tid атакувальних подій після старту експлойту) та <запис>.json
(статистика для вікон L). Модель не потрібна. Перезапуск пропускає вже оброблені записи.

Режими (--mode):
  tid  — потік-на-з'єднання (MySQL): атакувальні всі події потоків, у чиїх рядках (крім accept)
         є кортеж <4t>IP_атакуючого:порт->..., після старту експлойту;
  conn — процеси, що обслуговують різні з'єднання (Apache): подія атакувальна між accept із кортежем
         атакуючого і close цього fd у тому самому tid, а також усі події потомків (clone),
         створених у такому стані.

Usage:
    python3 label_attacker.py DATASET_LIDDS/CVE-2012-2122.zip tid --out DATASET_LIDDS/labels --window 256
"""

import argparse
import collections
import io
import json
import multiprocessing as mp
import os
import re
import sys
import time
import zipfile

import numpy as np

RES = re.compile(r"(?:^| )res=(-?\d+)")
VTID = re.compile(r" vtid=(\d+)")
FD = re.compile(r"fd=(\d+)\(")
CLONE_EVENTS = ("clone", "fork", "vfork", "clone3")


def label_record(inner: zipfile.ZipFile, mode: str, window: int) -> tuple[dict, np.ndarray, np.ndarray]:
    """Повертає (статистика, ts атакувальних подій, tid атакувальних подій) для одного запису."""
    meta = json.loads(inner.read([m for m in inner.namelist() if m.endswith(".json")][0]))
    attacker_ip = [c["ip"] for c in meta["container"] if c["role"] == "attacker"][0]
    t_ex = meta["time"]["exploit"][0]["absolute"] * 1e9
    pat = re.compile(r"<4t>" + re.escape(attacker_ip) + r":\d+->")
    ts_l, tid_l, flag_l = [], [], []
    tuple_tids = set()  # tid з рядками кортежу атакуючого (не accept)
    state = {}  # tid -> fd атакувального з'єднання
    closing = set()
    descendants = set()  # tid потомків атакувальних
    pending = {}  # vtid потомка -> True, якщо батько атакувальний (батьківський рядок прийшов першим)
    child_seen = {}  # vtid -> tid потомка (рядок потомка прийшов першим)
    with inner.open([m for m in inner.namelist() if m.endswith(".sc")][0]) as fh:
        for line in io.TextIOWrapper(fh, errors="replace"):
            p = line.split(" ", 7)
            if len(p) < 7:
                continue
            ts = int(p[0])
            if ts < t_ex:
                continue
            tid, ev, dr = p[4], p[5], p[6]
            rest = p[7] if len(p) > 7 else ""
            has = bool(pat.search(rest))
            if has:
                if ev != "accept":
                    tuple_tids.add(tid)
                fd = FD.search(rest)
                if fd and tid not in state:
                    state[tid] = fd.group(1)
            flag = tid in descendants or tid in state
            if ev in CLONE_EVENTS and dr == "<":
                r = RES.search(rest)
                res = int(r.group(1)) if r else -1
                if res > 0 and flag:  # батько: res — vtid потомка
                    if res in child_seen:
                        descendants.add(child_seen.pop(res))
                    else:
                        pending[res] = True
                elif res == 0:  # потомок: vtid у параметрах
                    v = VTID.search(rest)
                    if v:
                        vt = int(v.group(1))
                        if pending.pop(vt, False):
                            descendants.add(tid)
                            flag = True
                        else:
                            child_seen[vt] = tid
            if ev == "close" and dr == ">" and tid in state:
                fd = FD.search(rest)
                if fd and fd.group(1) == state[tid]:
                    closing.add(tid)
            if ev == "close" and dr == "<" and tid in closing:
                closing.discard(tid)
                state.pop(tid, None)
            ts_l.append(ts)
            tid_l.append(int(tid))
            flag_l.append(flag)
    ts_a, tid_a, flag_a = np.array(ts_l, dtype=np.int64), np.array(tid_l, dtype=np.int64), np.array(flag_l, dtype=bool)
    if mode == "tid":
        flag_a = np.isin(tid_a, np.array([int(t) for t in tuple_tids], dtype=np.int64))
    n = len(ts_a)
    # вікна по tid (без перекриття, лише повні) і глобальні вікна по послідовності подій
    order = np.argsort(tid_a, kind="stable")
    t_sorted, f_sorted = tid_a[order], flag_a[order]
    bounds = np.flatnonzero(np.diff(t_sorted)) + 1
    thr_w = thr_wa = short_events = n_short = 0
    for chunk in np.split(f_sorted, bounds):
        k = len(chunk) // window
        if k == 0:
            n_short += 1
            short_events += len(chunk)
            continue
        c = chunk[: k * window].reshape(k, window)
        thr_w += k
        thr_wa += int(c.any(axis=1).sum())
    kg = n // window
    g = flag_a[: kg * window].reshape(kg, window) if kg else np.zeros((0, window), bool)
    stats = {
        "mode": mode, "window": window, "events": n, "attacker_events": int(flag_a.sum()),
        "tids": int(len(np.unique(tid_a))), "attacker_tids": int(len(np.unique(tid_a[flag_a]))),
        "thread_windows": thr_w, "thread_windows_attack": thr_wa, "short_threads": n_short, "short_thread_events": short_events,
        "global_windows": kg, "global_windows_attack": int(g.any(axis=1).sum()) if kg else 0,
        "descendant_tids": len(descendants),
    }
    return stats, ts_a[flag_a], tid_a[flag_a]


def work(args: tuple) -> str:
    zip_path, member, out_dir, mode, window = args
    name = os.path.basename(member)[:-4]
    z = zipfile.ZipFile(zip_path)
    stats, ts, tid = label_record(zipfile.ZipFile(io.BytesIO(z.read(member))), mode, window)
    tmp = os.path.join(out_dir, name + ".tmp.npz")
    np.savez_compressed(tmp, ts=ts, tid=tid)
    os.replace(tmp, os.path.join(out_dir, name + ".npz"))
    with open(os.path.join(out_dir, name + ".json"), "w") as fh:
        json.dump(stats, fh)
    return name


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("zip_path")
    parser.add_argument("mode", choices=["tid", "conn"])
    parser.add_argument("--out", default="DATASET_LIDDS/labels")
    parser.add_argument("--window", type=int, default=256)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--budget_sec", type=float, default=140.0, help="ліміт часу одного запуску (продовження — повторним запуском)")
    args = parser.parse_args()
    scenario = os.path.basename(args.zip_path)[:-4]
    out_dir = os.path.join(args.out, scenario)
    os.makedirs(out_dir, exist_ok=True)
    z = zipfile.ZipFile(args.zip_path)
    members = sorted(n for n in z.namelist() if "/test/normal_and_attack/" in n and n.endswith(".zip") and "__MACOSX" not in n)
    todo = [(args.zip_path, m, out_dir, args.mode, args.window) for m in members
            if not os.path.exists(os.path.join(out_dir, os.path.basename(m)[:-4] + ".json"))]
    print(f"{scenario}: {len(members)} записів, залишилось {len(todo)}", flush=True)
    t0 = time.time()
    done = 0
    pool = mp.Pool(args.workers)
    it = pool.imap_unordered(work, todo)
    try:
        while done < len(todo) and time.time() - t0 < args.budget_sec:
            try:
                it.next(timeout=5)
                done += 1
            except mp.TimeoutError:
                continue
    finally:
        pool.terminate()
    print(f"оброблено {done}, залишилось {len(todo) - done}", flush=True)


if __name__ == "__main__":
    main()
