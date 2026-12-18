# -*- coding: utf-8 -*-
"""Frequency and dose of each event sequence, tabulated and plotted on the F–C plane (points only).

Frequency unit: /ry = per reactor-year. Dose: EAB TEDE (rem) at the dose read-out time used for the F–C (setting dose_time_s,
otherwise the last dose read-out time); the time is written on the plots and tables.
Frequency axis of the plots: 1e-12 to 1e1, extended downwards to the decade below the smallest positive mean or 5th-percentile
frequency when that is lower (zero frequencies are drawn on the lower edge).
"""
import csv
import math
import os
import textwrap
from typing import Dict, List

from .util import LOG, write_json

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


def pct(x, q):
    return float(np.percentile(x, q)) if np is not None and hasattr(x, "__len__") else float(x)


# ---------------------------------------------------------------- tables
def evaluate(seqs: List[dict], doses: Dict[str, float], freq_samples: Dict[str, object], wb, cfg, out_dir, log=LOG,
             tag="final"):
    """seqs: N and D event sequence records, doses: seq_id -> rem, freq_samples: seq_id -> frequency samples (numpy array) or empty.
    Returns a dict (results by event sequence). Files: fc_sequences_<tag>.csv, fc_<tag>.json"""
    os.makedirs(out_dir, exist_ok=True)
    rows = []
    for s in seqs:
        sid = s["seq_id"]
        d = doses.get(sid)
        if d is None:
            continue
        fs = freq_samples.get(sid)
        if fs is not None and np is not None:
            fm, f5, f95 = float(np.mean(fs)), pct(fs, 5), pct(fs, 95)
        else:
            fm, f5, f95 = s["frequency"], s.get("frequency_p5", s["frequency"]), s.get("frequency_p95", s["frequency"])
        rows.append({"seq_id": sid, "end_state": s["end_state"], "history": s["history"], "dose_rem": d,
                     "freq_mean": fm, "freq_p5": f5, "freq_p95": f95})
    _csv(os.path.join(out_dir, "fc_sequences_%s.csv" % tag), rows,
         ["seq_id", "end_state", "dose_rem", "freq_mean", "freq_p5", "freq_p95", "history"])
    res = {"sequences": rows, "dose_time_h": cfg.get("dose_time_h"), "tree_method": cfg.get("tree_method") or "ddet",
           "n_samples": cfg.get("mc_samples")}
    write_json(os.path.join(out_dir, "fc_%s.json" % tag), res)
    return res


def _csv(path, rows, cols):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([("%.6e" % r[c]) if isinstance(r.get(c), float) else r.get(c) for c in cols])


# ---------------------------------------------------------------- plots
def _xmin(res):
    """Lower end of the dose axis: 1e-4 rem, or lower (down to 1e-9 rem) so that small positive doses are shown where they are."""
    ds = [r["dose_rem"] for r in res.get("sequences", [])]
    pos = [float(d) for d in ds if d and d > 0]
    if not pos or min(pos) >= 1e-4:
        return 1e-4
    return max(10.0 ** np.floor(np.log10(min(pos))), 1e-9)


def _ymin(res):
    """Lower end of the frequency axis: 1e-12, or the decade below the smallest positive mean or 5th-percentile frequency if that
    is lower (so that low-frequency points are not cut off). Not below 1e-30."""
    rows = res.get("sequences", [])
    fs = [r.get(k) for r in rows for k in ("freq_mean", "freq_p5")]
    pos = [float(f) for f in fs if isinstance(f, (int, float)) and f > 0 and math.isfinite(f)]
    if not pos:
        return 1e-12
    lo = 10.0 ** (math.floor(math.log10(min(pos)) - 1e-9))         # a value of exactly 1e-14 gives 1e-15 (not on the edge)
    return max(min(1e-12, lo), 1e-30)


def plot(res, path, title="", dose_time_h=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams["font.family"] = ["DejaVu Sans", "Malgun Gothic"]   # CJK text falls back to Malgun Gothic. With Malgun Gothic first, the minus sign of log-axis exponents shows as a box
    plt.rcParams["axes.unicode_minus"] = False
    fig, ax = plt.subplots(figsize=(7.2, 5.6), dpi=150)
    xmin = _xmin(res)
    ymin = _ymin(res)
    mc = res.get("tree_method") == "mcet"
    for es, col, mk in (("N", "#2471a3", "o"), ("D", "#d35400", "s")):
        pts = [r for r in res["sequences"] if r["end_state"] == es]
        if not pts:
            continue
        x = [max(r["dose_rem"], xmin) for r in pts]                    # a dose of 0 is drawn at the left edge
        y = [max(r["freq_mean"], ymin) for r in pts]                    # a frequency of 0 is drawn at the lower edge
        lo = [max(r["freq_mean"] - r["freq_p5"], 0) for r in pts]
        hi = [max(r["freq_p95"] - r["freq_mean"], 0) for r in pts]
        ax.errorbar(x, y, yerr=[lo, hi], fmt=mk, ms=4, color=col, ecolor=col, elinewidth=0.6, alpha=0.75, capsize=0,
                    label=("MCET samples, " if mc else "") + {"N": "no core damage", "D": "core damage"}[es] + " (%d)" % len(pts))
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlim(xmin, 1e4)
    ax.set_ylim(ymin, 1e1)
    if dose_time_h is None:
        tlab = ""
    else:
        from .pipeline import hms
        tlab = ", " + hms(dose_time_h * 3600.0)
    ax.set_xlabel("EAB TEDE (rem)%s" % tlab)
    ax.set_ylabel("Frequency (/ry)")
    if title:
        ax.set_title(textwrap.fill(title, 95) if len(title) > 95 else title, fontsize=10 if len(title) <= 95 else 9)   # long titles on two lines
    ax.grid(True, which="major", color="0.85", lw=0.6)
    ax.legend(fontsize=6.5, loc="lower left", frameon=False)
    fig.tight_layout()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path
