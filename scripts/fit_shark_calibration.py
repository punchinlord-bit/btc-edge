#!/usr/bin/env python
"""Chronological out-of-sample calibration fit for the Shark BTC-15m model.

Reads the settled BTC windows (``btc_15m_brain.db.window_outcomes``), splits
STRICTLY chronologically (oldest 70% train, most recent 30% test — NO shuffle,
NO lookahead), and compares four calibrators on the held-out 30%:

  (a) raw ``model_prob_up``
  (b) ``w_base=0.50`` book-mid shrink (book_mid fixed at 0.50 == temperature T=2)
  (c) temperature scaling on logits (T fit on train)
  (d) Platt scaling (logistic regression on logits, fit on train)

Reports OOS Brier, Log-Loss, ECE, and a 10-bin reliability table per method.
READ-ONLY against the data store.
"""
from __future__ import annotations

import math
import sqlite3

import numpy as np

DB = "data/btc_15m_brain.db"


def logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -50, 50)))


def brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2))


def logloss(p: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def ece(p: np.ndarray, y: np.ndarray, n_bins: int = 10) -> float:
    acc = conf = 0.0
    n = len(p)
    for lo in range(n_bins):
        a, b = lo / n_bins, (lo + 1) / n_bins
        idx = (p >= a) & (p < b) if lo < n_bins - 1 else (p >= a) & (p <= b)
        if not idx.any():
            continue
        acc += abs(np.mean(p[idx]) - np.mean(y[idx])) * idx.sum() / n
    return float(acc)


def reliability(p: np.ndarray, y: np.ndarray, n_bins: int = 10) -> list[tuple[str, float, float, int]]:
    rows = []
    for lo in range(n_bins):
        a, b = lo / n_bins, (lo + 1) / n_bins
        idx = (p >= a) & (p < b) if lo < n_bins - 1 else (p >= a) & (p <= b)
        if idx.sum() == 0:
            continue
        rows.append((f"{a:.1f}-{b:.1f}", float(np.mean(p[idx])), float(np.mean(y[idx])), int(idx.sum())))
    return rows


def fit_temperature(z_tr: np.ndarray, y_tr: np.ndarray) -> float:
    best_t, best_ll = 1.0, float("inf")
    for t in np.arange(0.5, 4.01, 0.05):
        p = sigmoid(z_tr / t)
        ll = logloss(p, y_tr)
        if ll < best_ll:
            best_ll, best_t = ll, float(t)
    return best_t


def fit_platt(z_tr: np.ndarray, y_tr: np.ndarray) -> tuple[float, float]:
    # logistic regression via gradient descent on (a * z + b)
    a, b = 1.0, 0.0
    lr = 0.05
    for _ in range(2000):
        p = sigmoid(a * z_tr + b)
        err = p - y_tr
        ga = float(np.mean(err * z_tr))
        gb = float(np.mean(err))
        a -= lr * ga
        b -= lr * gb
    return a, b


def main() -> None:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "select window_start_ts, model_prob_up, kalshi_outcome from window_outcomes "
        "where kalshi_outcome in ('up','down') and model_prob_up is not null "
        "order by window_start_ts asc"
    ).fetchall()
    con.close()

    p_raw = np.array([r[1] for r in rows], dtype=float)
    y = np.array([1.0 if r[2] == "up" else 0.0 for r in rows], dtype=float)
    n = len(p_raw)
    n_tr = int(n * 0.70)

    # Strict chronological split (oldest 70% train, newest 30% test).
    p_tr, y_tr = p_raw[:n_tr], y[:n_tr]
    p_te, y_te = p_raw[n_tr:], y[n_tr:]

    z_tr, z_te = logit(p_tr), logit(p_te)

    T = fit_temperature(z_tr, y_tr)
    a, b = fit_platt(z_tr, y_tr)

    methods = {
        "(a) raw model_prob": p_te,
        "(b) w_base=0.50 shrink": sigmoid(0.5 * z_te),
        "(c) temperature": sigmoid(z_te / T),
        "(d) platt": sigmoid(a * z_te + b),
    }

    print(f"settled windows: {n}  (train={n_tr}, test={n - n_tr})")
    print(f"fitted temperature T={T:.3f}   platt a={a:.3f} b={b:.3f}\n")
    print(f"{'method':<24} {'Brier':>8} {'LogLoss':>9} {'ECE':>8}")
    for name, p in methods.items():
        print(f"{name:<24} {brier(p, y_te):>8.4f} {logloss(p, y_te):>9.4f} {ece(p, y_te):>8.4f}")

    print("\n10-bin reliability (OOS) per method:")
    for name, p in methods.items():
        print(f"\n  {name}")
        print(f"    {'bin':<8} {'pred_avg':>9} {'actual':>8} {'n':>5}")
        for b, pa, aa, nn in reliability(p, y_te):
            print(f"    {b:<8} {pa:>9.3f} {aa:>8.3f} {nn:>5}")


if __name__ == "__main__":
    main()
