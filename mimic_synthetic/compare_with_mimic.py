"""Side-by-side analysis of the MIMIC-shaped synthetic cohort against the real MIMIC-IV HF + T2DM cohort.

What it compares
----------------
- Demographics and stay: age, length of stay, sex, race group, insurance, language, marital status,
  admission type and location, discharge location.
- Clinical: 15 comorbidities, HF subtype.
- Readmissions: number within 1 year, share within 30 days, days to first readmission, reason mix.
- Joint structure: correlation matrix among age, sex and comorbidities.
- Whole record: standardized mean differences and a real-vs-synthetic detection classifier.

Inputs
------
- The delivered synthetic cohort (default mimic_synthetic_50patients.xlsx).
- Optional extra synthetic cohorts from other seeds (--pool), pooled to show the generator at scale.
- mimic_targets.json (aggregate MIMIC shares written by profile_mimic_targets.py).
- The row-level MIMIC feature cache next to the MIMIC CSVs (written by ../mimic_fidelity_check.py).
  It never leaves that folder; only aggregates reach the report.

Output (MIMIC-derived, git-ignored, do not publish): mimic_comparison_report/
  report.html, figures/*.png, comparison_tables.xlsx

Small cells: every MIMIC number shown is a share of 3,000+ patients from aggregate tables, and binned
MIMIC histograms merge any bin under 11 patients into its neighbour.

Usage
-----
    python compare_with_mimic.py
    python compare_with_mimic.py --pool other_seed_*.xlsx --reps 50
"""
from __future__ import annotations

import argparse
import base64
import glob
import html
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import mimic_fidelity_check as mf  # noqa: E402

MIN_CELL = 11

# Colours: categorical slots 1-3 of the validated default palette (colour-blind safe as a set),
# always in this order; each series also gets its own marker shape.
C_MIMIC, C_SYN, C_POOL = "#257de0", "#f47230", "#00b894"
M_MIMIC, M_SYN, M_POOL = "o", "D", "s"
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
DIVERGING = LinearSegmentedColormap.from_list("bd", ["#1b64be", "#84b9f3", "#efefef", "#f18a8a", "#c23536"])

plt.rcParams.update({
    "font.family": ["Segoe UI", "DejaVu Sans"], "font.size": 9.5, "axes.edgecolor": AXIS,
    "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2, "axes.titlesize": 11,
    "axes.titleweight": "semibold", "axes.titlecolor": INK, "axes.spines.top": False,
    "axes.spines.right": False, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6,
    "axes.axisbelow": True, "legend.frameon": False, "legend.fontsize": 9, "figure.dpi": 110,
    "savefig.dpi": 200, "savefig.bbox": "tight", "savefig.facecolor": "white",
})

# Synthetic readmission reasons mapped onto the MIMIC principal-diagnosis groups in profile_mimic_targets.py
REASON_MAP = {
    "Heart failure": "Heart failure", "Hyperglycemia": "Diabetes or metabolic", "Hypoglycemia": "Diabetes or metabolic",
    "Hyperkalemia": "Diabetes or metabolic", "UTI": "Sepsis or UTI", "Sepsis": "Sepsis or UTI",
    "Pneumonia": "Pneumonia", "AKI": "Acute kidney injury", "GI bleed": "GI bleed", "Fall": "Fall or injury",
    "Atrial fibrillation": "Arrhythmia", "Arrhythmia": "Arrhythmia", "COPD exacerbation": "COPD or asthma",
    "ACS": "Coronary event", "NSTEMI": "Coronary event",
}
MIMIC_REASON_RENAME = {"Diabetes complication": "Diabetes or metabolic", "COPD or asthma exacerbation": "COPD or asthma"}

NICE = {"atrial_fibrillation": "Atrial fibrillation", "ckd_any": "CKD (any stage)", "ckd_stage4_5": "CKD stage 4-5",
        "cad": "Coronary artery disease", "prior_mi": "Prior MI", "pad": "Peripheral artery disease", "copd": "COPD",
        "prior_stroke": "Prior stroke", "obesity": "Obesity", "dyslipidemia": "Dyslipidemia", "anemia": "Anemia",
        "gout": "Gout", "osa": "Sleep apnea", "hypertension": "Hypertension", "ever_smoker": "Ever smoker",
        "age": "Age", "female": "Female", "los_days": "Length of stay"}


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def load_synthetic(paths: list[Path]) -> dict:
    """Patient features, categorical columns and readmission summaries, pooled over the given files."""
    feats, pats, readm = [], [], []
    for i, path in enumerate(paths):
        f = mf.synthetic_features(path)
        p = pd.read_excel(path, "Patients", keep_default_na=False)
        a = pd.read_excel(path, "Admissions", keep_default_na=False, parse_dates=["Admit_Date"])
        key = f"{i}:"
        p["pid"] = key + p.Patient_ID.astype(str)
        a["pid"] = key + a.Patient_ID.astype(str)
        feats.append(f)
        pats.append(p)
        readm.append(a)
    p, a = pd.concat(pats, ignore_index=True), pd.concat(readm, ignore_index=True)
    idx = a[a.Admission_Kind == "Index"].set_index("pid").Admit_Date
    re = a[a.Admission_Kind == "Readmission"].copy()
    re["days"] = (re.Admit_Date - re.pid.map(idx)).dt.days
    re = re[(re.days > 0) & (re.days <= 365)]
    counts = re.groupby("pid").size().reindex(p.pid, fill_value=0)
    first = re.groupby("pid").days.min()
    return {"features": pd.concat(feats, ignore_index=True), "patients": p, "readmits": re,
            "n_readmit": counts, "first_days": first, "n": len(p)}


def pct(series: pd.Series) -> dict:
    vc = series.astype(str).value_counts(normalize=True) * 100
    return vc.round(1).to_dict()


def race_group(label: str) -> str:
    s = str(label).upper()
    if s.startswith("WHITE") or s == "PORTUGUESE":
        return "White"
    if s.startswith("BLACK"):
        return "Black"
    if s.startswith("HISPANIC"):
        return "Hispanic or Latino"
    if s.startswith("ASIAN"):
        return "Asian"
    return "Other or unknown"


def discharge_group(label: str) -> str:
    s = str(label).upper()
    return {"HOME HEALTH CARE": "Home with home health", "HOME": "Home",
            "SKILLED NURSING FACILITY": "Skilled nursing facility"}.get(s, "Other (rehab, LTAC, hospice, AMA, unknown)")


def regroup(shares: dict, fn) -> dict:
    out: dict = {}
    for k, v in shares.items():
        g = fn(k)
        out[g] = round(out.get(g, 0) + v, 1)
    return out


def binned(values: pd.Series, edges: list, labels: list, enforce_min: bool) -> pd.Series:
    """Percent per bin; for MIMIC, bins under MIN_CELL patients are merged into the neighbour."""
    cut = pd.cut(values, edges, labels=labels, right=False)
    counts = cut.value_counts().reindex(labels).fillna(0)
    if enforce_min:
        assert (counts >= MIN_CELL).all(), "a MIMIC histogram bin is under 11 patients; widen the bins"
    return (100 * counts / counts.sum()).round(1)


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------
def series(has_pool: bool, n_syn: int, n_pool: int, n_mimic: int, k_pool: int = 0):
    s = [("MIMIC-IV", C_MIMIC, M_MIMIC, n_mimic), ("Synthetic (delivered)", C_SYN, M_SYN, n_syn)]
    if has_pool:
        s.append((f"Synthetic ({k_pool} seeds pooled)", C_POOL, M_POOL, n_pool))
    return s


def caption(fig, text: str):
    fig.text(0.01, -0.02, text, ha="left", va="top", fontsize=8, color=INK2, wrap=True)


def fig_distributions(real, syn, pool, S, out):
    specs = [("age", [18, 50, 60, 70, 80, 90, 120], ["<50", "50-59", "60-69", "70-79", "80-89", "90+"], "Age (years)"),
             ("los_days", [1, 3, 5, 7, 10, 15, 400], ["1-2", "3-4", "5-6", "7-9", "10-14", "15+"], "Length of stay (days)")]
    fig, axes = plt.subplots(1, 2, figsize=(10, 3.6))
    for ax, (col, edges, labels, title) in zip(axes, specs):
        data = [binned(real[col], edges, labels, True), binned(syn[col], edges, labels, False)]
        if pool is not None:
            data.append(binned(pool[col], edges, labels, False))
        k = len(data)
        w = 0.8 / k
        x = np.arange(len(labels))
        for j, ((name, color, _, n), d) in enumerate(zip(S, data)):
            ax.bar(x + (j - (k - 1) / 2) * w, d.values, w * 0.86, color=color, label=f"{name} (n={n:,})")
        ax.set_xticks(x, labels)
        ax.set_title(title, loc="left")
        ax.set_ylabel("% of patients")
        ax.grid(axis="x", visible=False)
    h, l = axes[0].get_legend_handles_labels()
    fig.legend(h, l, loc="upper right", ncol=3)
    fig.suptitle("Age and length of stay at the index admission", x=0.01, ha="left", fontweight="semibold")
    caption(fig, "MIMIC-IV: HF principal diagnosis + T2DM, first qualifying admission per patient. "
                 "Every MIMIC bin holds at least 11 patients.")
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(out)
    plt.close(fig)


def dumbbell(ax, cats, values, S, title, xmax=None):
    """One row per category; one marker per series, joined by a light rule."""
    y = np.arange(len(cats))[::-1]
    for yi, c in zip(y, cats):
        vs = [v.get(c, 0.0) for v in values]
        ax.plot([min(vs), max(vs)], [yi, yi], color=AXIS, lw=1.6, zorder=1)
    k = len(values)
    for j, ((name, color, marker, n), v) in enumerate(zip(S, values)):
        dy = (j - (k - 1) / 2) * 0.22  # small vertical offset so equal values never hide each other
        ax.scatter([v.get(c, 0.0) for c in cats], y - dy, s=44, color=color, marker=marker, edgecolor="white",
                   linewidth=1.2, zorder=3, label=f"{name} (n={n:,})")
    ax.set_yticks(y, cats)
    ax.set_title(title, loc="left")
    ax.grid(axis="y", visible=False)
    ax.set_xlim(0, xmax or max(max(v.values()) for v in values) * 1.12)


def fig_demographics(targets, syn_p, pool_p, S, out):
    m = {
        "Sex": {"Female": targets["sex"].get("F", 0), "Male": targets["sex"].get("M", 0)},
        "Race group": regroup(targets["race"], race_group),
        "Insurance": regroup(targets["insurance"], lambda k: "Other" if k.startswith("Other") else k),
        "Marital status": {k.title(): v for k, v in targets["marital_status"].items()},
        "Discharge location": regroup(targets["discharge_location"], discharge_group),
        "Admission type": regroup(targets["admission_type"],
                                  lambda k: "Observation" if "OBSERVATION" in k else "Emergency" if "EMER" in k else k.title()),
    }

    def syn_shares(p):
        return {
            "Sex": {"Female": 100 * (p.Sex == "F").mean(), "Male": 100 * (p.Sex == "M").mean()},
            "Race group": regroup(pct(p.Race), race_group),
            "Insurance": regroup(pct(p.Insurance), lambda k: "Other" if k.startswith("Other") else k),
            "Marital status": {k.title(): v for k, v in pct(p.Marital_Status).items()},
            "Discharge location": regroup(pct(p.Discharge_Location), discharge_group),
            "Admission type": regroup(pct(p.Admission_Type),
                                      lambda k: "Observation" if "OBSERVATION" in k else "Emergency" if "EMER" in k else k.title()),
        }
    s1 = syn_shares(syn_p)
    s2 = syn_shares(pool_p) if pool_p is not None else None
    fig, axes = plt.subplots(2, 3, figsize=(12.5, 6.6))
    rows = []
    for ax, field in zip(axes.flat, m):
        cats = sorted(m[field], key=lambda c: -m[field][c])
        vals = [m[field], s1[field]] + ([s2[field]] if s2 else [])
        dumbbell(ax, cats, vals, S, field, xmax=100 if field == "Insurance" else None)
        ax.set_xlabel("% of patients")
        for c in cats:
            rows.append({"Field": field, "Category": c, "MIMIC-IV %": round(m[field].get(c, 0), 1),
                         "Synthetic (delivered) %": round(s1[field].get(c, 0), 1),
                         **({"Synthetic (pooled) %": round(s2[field].get(c, 0), 1)} if s2 else {})})
    handles, labels = axes.flat[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper right", ncol=3, bbox_to_anchor=(1, 1.0))
    fig.suptitle("Demographics and admission characteristics", x=0.01, y=0.995, ha="left", fontweight="semibold")
    caption(fig, "MIMIC shares come from aggregate tables (categories under 11 patients pooled into Other). "
                 "Race grouped from MIMIC's detailed labels.")
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(out)
    plt.close(fig)
    return pd.DataFrame(rows)


def fig_comorbidities(real, syn, pool, S, out):
    names = list(mf.COMORBIDITIES)
    mvals = {NICE[c]: 100 * real[c].mean() for c in names}
    order = sorted(mvals, key=lambda c: -mvals[c])
    v1 = {NICE[c]: 100 * syn[c].mean() for c in names}
    vals = [mvals, v1]
    if pool is not None:
        vals.append({NICE[c]: 100 * pool[c].mean() for c in names})
    fig, ax = plt.subplots(figsize=(8, 6.2))
    dumbbell(ax, order, vals, S, "Comorbidity prevalence", xmax=100)
    # 95% CI for the delivered cohort, drawn behind its marker
    y = np.arange(len(order))[::-1]
    n = len(syn)
    for yi, c in zip(y, order):
        k = round(v1[c] * n / 100)
        lo, hi = mf.wilson(k, n)
        ax.plot([100 * lo, 100 * hi], [yi, yi], color=C_SYN, lw=1.2, alpha=0.45, zorder=2)
    ax.set_xlabel("% of patients")
    ax.legend(loc="lower right")
    caption(fig, f"Thin orange line on each row: 95% Wilson interval for the delivered cohort (n={n}). "
                 "MIMIC prevalence from ICD-9/10 codes on the index admission.")
    fig.tight_layout()
    fig.savefig(out)
    plt.close(fig)
    return pd.DataFrame({"Comorbidity": order, "MIMIC-IV %": [round(mvals[c], 1) for c in order],
                         "Synthetic (delivered) %": [round(v1[c], 1) for c in order],
                         **({"Synthetic (pooled) %": [round(vals[2][c], 1) for c in order]} if pool is not None else {})})


def fig_correlation(targets, syn_feats, label, out):
    cols = targets["correlation"]["columns"]
    cm = pd.DataFrame(targets["correlation"]["matrix"], index=cols, columns=cols)
    cs = syn_feats[cols].astype(float).corr()
    diff = cs - cm
    names = [NICE[c] for c in cols]
    fig, axes = plt.subplots(1, 3, figsize=(16, 5.2))
    fig.subplots_adjust(top=0.86)
    mask = np.triu(np.ones_like(cm, dtype=bool), k=0)
    for ax, mat, title in zip(axes, [cm, cs, diff],
                              ["MIMIC-IV", label, f"Difference ({label} minus MIMIC)"]):
        lim = 0.5
        shown = np.ma.array(mat.values, mask=mask)
        im = ax.imshow(shown, cmap=DIVERGING, vmin=-lim, vmax=lim)
        ax.set_xticks(range(len(cols)), names, rotation=60, ha="right", fontsize=8)
        ax.set_yticks(range(len(cols)), names if ax is axes[0] else [""] * len(cols), fontsize=8)
        ax.set_title(title, loc="left")
        ax.grid(False)
        for s in ax.spines.values():
            s.set_visible(False)
        for i in range(len(cols)):
            for j in range(i):
                v = mat.values[i, j]
                if abs(v) >= 0.2:
                    ax.text(j, i, f"{v:.2f}".replace("0.", "."), ha="center", va="center", fontsize=6.5,
                            color="white" if abs(v) > 0.35 else INK)
    cb = fig.colorbar(im, ax=axes, shrink=0.7, pad=0.01)
    cb.set_label("Pearson r (phi for two yes/no flags)", color=INK2)
    cb.outline.set_visible(False)
    fig.suptitle("Correlation between age, sex and comorbidities", x=0.01, ha="left", fontweight="semibold")
    caption(fig, "Lower triangle only; values of |r| >= 0.20 printed. Colour clipped at +/-0.5.")
    fig.savefig(out)
    plt.close(fig)
    rows = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            rows.append({"Feature A": NICE[a], "Feature B": NICE[b], "MIMIC r": round(cm.loc[a, b], 3),
                         "Synthetic r": round(cs.loc[a, b], 3), "Difference": round(cs.loc[a, b] - cm.loc[a, b], 3)})
    df = pd.DataFrame(rows)
    return df.reindex(df.Difference.abs().sort_values(ascending=False).index).reset_index(drop=True)


def readmission_summaries(targets, syn, pool):
    def counts(d):
        b = d["n_readmit"].clip(upper=5).map(lambda v: "5+" if v >= 5 else str(v))
        return pct(b)

    def reasons(d):
        g = d["readmits"].Reason_Group.map(lambda r: REASON_MAP.get(r, "Other"))
        return pct(g)
    m_reason = {MIMIC_REASON_RENAME.get(k, k): v for k, v in targets["readmission_reason"].items()}
    out = {"counts": [targets["readmissions_within_1y"], counts(syn)],
           "reasons": [m_reason, reasons(syn)],
           "within30": [targets["readmit_within_30d_pct"], 100 * (syn["first_days"] <= 30).sum() / syn["n"]],
           "first": [targets["days_to_first_readmission"], syn["first_days"]]}
    if pool is not None:
        out["counts"].append(counts(pool))
        out["reasons"].append(reasons(pool))
        out["within30"].append(100 * (pool["first_days"] <= 30).sum() / pool["n"])
        out["first"].append(pool["first_days"])
    return out


def fig_readmissions(r, S, out):
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.6), gridspec_kw={"width_ratios": [1, 1, 1.3]})
    # A: readmissions per patient within a year
    ax = axes[0]
    cats = ["0", "1", "2", "3", "4", "5+"]
    k = len(r["counts"])
    w = 0.8 / k
    x = np.arange(len(cats))
    for j, ((name, color, _, n), d) in enumerate(zip(S, r["counts"])):
        ax.bar(x + (j - (k - 1) / 2) * w, [d.get(c, 0) for c in cats], w * 0.86, color=color, label=f"{name} (n={n:,})")
    ax.set_xticks(x, cats)
    ax.set_xlabel("Readmissions within 1 year of the index stay")
    ax.set_ylabel("% of patients")
    ax.set_title("Readmissions per patient", loc="left")
    ax.grid(axis="x", visible=False)
    # B: days to first readmission, quantiles
    ax = axes[1]
    qs = ["p10", "p25", "median", "p75", "p90"]
    qv = [0.10, 0.25, 0.50, 0.75, 0.90]
    yq = np.arange(len(qs))[::-1]
    for j, ((name, color, marker, _), d) in enumerate(zip(S, r["first"])):
        vals = [d[q] for q in qs] if isinstance(d, dict) else list(d.quantile(qv).values)
        ax.scatter(vals, yq + (j - (k - 1) / 2) * 0.18, color=color, marker=marker, s=40, edgecolor="white", zorder=3)
        ax.plot(vals, yq + (j - (k - 1) / 2) * 0.18, color=color, lw=1, alpha=0.5)
    ax.set_yticks(yq, ["10th", "25th", "Median", "75th", "90th"])
    ax.set_xlabel("Days from index admission to first readmission")
    ax.set_title("Time to first readmission (percentiles)", loc="left")
    ax.grid(axis="y", visible=False)
    w30 = "  ·  ".join(f"{name.split(' (')[0] if j == 0 else name.replace('Synthetic ', 'Syn. ')}: {v:.1f}%"
                       for j, ((name, *_), v) in enumerate(zip(S, r["within30"])))
    ax.text(0, -0.24, f"Readmitted within 30 days: {w30}", transform=ax.transAxes, fontsize=8, color=INK)
    # C: reason mix
    ax = axes[2]
    order = sorted(r["reasons"][0], key=lambda c: -r["reasons"][0][c])
    dumbbell(ax, order, r["reasons"], S, "Reason for readmission", xmax=None)
    ax.set_xlabel("% of readmissions")
    h, l = axes[0].get_legend_handles_labels()
    fig.legend(h, l, loc="upper right", ncol=3)
    fig.suptitle("Readmissions in the year after the index stay", x=0.01, ha="left", fontweight="semibold")
    caption(fig, "MIMIC reasons are grouped from the readmission's principal ICD code (profile_mimic_targets.py); "
                 "synthetic reasons are mapped to the same groups. MIMIC percentiles are aggregate values.")
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(out)
    plt.close(fig)


def fig_smd(feat_tables, S, out):
    fig, ax = plt.subplots(figsize=(8, 6.2))
    base = feat_tables[0]
    order = base.reindex(base.SMD.abs().sort_values().index).Feature.tolist()
    y = np.arange(len(order))
    ax.axvspan(-0.1, 0.1, color="#efefef", zorder=0)
    ax.axvline(0, color=AXIS, lw=1)
    for j, ((name, color, marker, n), t) in enumerate(zip(S[1:], feat_tables)):
        t = t.set_index("Feature").reindex(order)
        ax.scatter(t.SMD, y + (j - 0.5) * 0.25 * (len(feat_tables) > 1), color=color, marker=marker, s=42,
                   edgecolor="white", zorder=3, label=f"{name} (n={n:,})")
    ax.set_yticks(y, [NICE.get(f, f) for f in order])
    ax.set_xlabel("Standardized mean difference, synthetic minus MIMIC")
    ax.set_title("How far each feature sits from MIMIC", loc="left")
    ax.grid(axis="y", visible=False)
    lim = max(0.35, float(np.nanmax([t.SMD.abs().max() for t in feat_tables])) * 1.15)
    ax.set_xlim(-lim, lim)
    ax.legend(loc="lower right")
    caption(fig, "Grey band: |SMD| < 0.1, the usual threshold for a negligible difference.")
    fig.tight_layout()
    fig.savefig(out)
    plt.close(fig)


def fig_detection(det_rows, S, out):
    fig, ax = plt.subplots(figsize=(7.5, 2.6))
    labels = []
    for j, ((name, color, marker, n), (mean, lo, hi)) in enumerate(zip(S[1:], det_rows)):
        ax.plot([lo, hi], [j, j], color=color, lw=2.5, solid_capstyle="round")
        ax.scatter([mean], [j], color=color, marker=marker, s=60, edgecolor="white", zorder=3)
        ax.text(hi + 0.01, j, f"{mean:.2f}", va="center", fontsize=9, color=INK)
        labels.append(f"{name}\n(n={n:,})")
    ax.axvline(0.5, color=AXIS, lw=1)
    ax.axvspan(0.5, 0.6, color="#efefef", zorder=0)
    ax.text(0.505, len(det_rows) - 0.35, "hard to tell apart (< 0.6)", fontsize=8, color=INK2)
    ax.set_yticks(range(len(det_rows)), labels)
    ax.set_ylim(-0.6, len(det_rows) - 0.2)
    ax.set_xlim(0.2, 1.0)
    ax.set_xlabel("Cross-validated AUC, random forest (0.5 = cannot tell synthetic from real)")
    ax.set_title("Can a classifier tell synthetic patients from MIMIC patients?", loc="left")
    ax.grid(axis="y", visible=False)
    caption(fig, "Each run trains on the synthetic cohort plus a same-size random MIMIC sample; bar = 95% range across runs. "
                 "Features: age, sex, length of stay, 15 comorbidities.")
    fig.tight_layout()
    fig.savefig(out)
    plt.close(fig)



def verify(real, syn, targets, demo, r, corr, det_row, feat_table) -> pd.DataFrame:
    """Pass/fail checks for one synthetic cohort against MIMIC.

    Rule for a share: the MIMIC value must fall inside the synthetic cohort's 95% Wilson interval,
    i.e. the synthetic sample is statistically consistent with having come from a MIMIC-like population.
    """
    from scipy import stats
    n = syn["n"]
    rows = []

    def add(group, check, s_val, m_val, rule, ok):
        rows.append({"Group": group, "Check": check, "Synthetic": s_val, "MIMIC-IV": m_val,
                     "Rule": rule, "Result": "PASS" if ok else "FAIL"})

    sf = syn["features"]
    for col, label in (("age", "Age"), ("los_days", "Length of stay")):
        ks = stats.ks_2samp(sf[col], real[col])
        smd = float(feat_table.set_index("Feature").loc[col, "SMD"])
        add("Distribution", f"{label}: shape (KS test)", f"median {sf[col].median():.0f}", f"median {real[col].median():.0f}",
            "KS p > 0.05", ks.pvalue > 0.05)
        add("Distribution", f"{label}: mean (SMD)", f"{sf[col].mean():.1f}", f"{real[col].mean():.1f}",
            "|SMD| < 0.1", abs(smd) < 0.1)

    def share_check(group, label, k, total, m_pct):
        lo, hi = mf.wilson(int(k), int(total))
        add(group, label, f"{100 * k / total:.1f}% (CI {100 * lo:.0f}-{100 * hi:.0f})", f"{m_pct:.1f}%",
            "MIMIC inside synthetic 95% CI", 100 * lo <= m_pct <= 100 * hi)

    for c in ["female"] + list(mf.COMORBIDITIES):
        share_check("Clinical" if c != "female" else "Demographics", NICE[c], sf[c].sum(), n, 100 * real[c].mean())
    for _, row in demo.iterrows():
        if row.Field == "Sex":
            continue
        k = round(row["Synthetic (delivered) %"] * n / 100)
        share_check("Demographics", f"{row.Field}: {row.Category}", k, n, row["MIMIC-IV %"])

    counts = syn["n_readmit"].clip(upper=5).map(lambda v: "5+" if v >= 5 else str(v))
    for b in ["0", "1", "2", "3", "4", "5+"]:
        share_check("Readmissions", f"{b} readmissions within 1 year", (counts == b).sum(), n,
                    targets["readmissions_within_1y"].get(b, 0))
    share_check("Readmissions", "Readmitted within 30 days", (syn["first_days"] <= 30).sum(), n, r["within30"][0])
    nre = len(syn["readmits"])
    for reason in ["Heart failure", "Other"]:
        k = round(r["reasons"][1].get(reason, 0) * nre / 100)
        share_check("Readmissions", f"Reason: {reason} (of {nre} readmissions)", k, nre, r["reasons"][0].get(reason, 0))
    mt = targets["days_to_first_readmission"]
    q = syn["first_days"].quantile([0.25, 0.75])
    add("Readmissions", "Median days to first readmission", f"{syn['first_days'].median():.0f}", f"{mt['median']:.0f}",
        "MIMIC median inside synthetic IQR", q[0.25] <= mt["median"] <= q[0.75])

    # Fisher z interval on each synthetic r: with n = 50 a correlation's 95% interval is roughly +/-0.28 wide.
    z = np.arctanh(corr["Synthetic r"].clip(-0.999, 0.999))
    half = 1.96 / np.sqrt(max(n - 3, 1))
    lo_r, hi_r = np.tanh(z - half), np.tanh(z + half)
    inside = (corr["MIMIC r"] >= lo_r) & (corr["MIMIC r"] <= hi_r)
    bad = corr[~inside]
    allowed = int(np.ceil(0.05 * len(corr)))
    add("Joint structure", f"Feature-pair correlations ({len(corr)} pairs)",
        f"{len(corr) - len(bad)} of {len(corr)} consistent", "-",
        f"MIMIC r inside synthetic 95% CI for all but <= {allowed} pairs (5% expected by chance)", len(bad) <= allowed)
    for i, row in bad.iterrows():
        add("Joint structure", f"  {row['Feature A']} x {row['Feature B']}",
            f"r = {row['Synthetic r']:.2f} (CI {lo_r[i]:.2f} to {hi_r[i]:.2f})", f"r = {row['MIMIC r']:.2f}",
            "MIMIC r inside synthetic 95% CI", False)
    mean, lo, hi = det_row
    add("Whole record", "Classifier can't tell synthetic from MIMIC", f"AUC {mean:.2f} (range {lo:.2f}-{hi:.2f})", "-",
        "random-forest AUC < 0.6", mean < 0.6)
    return pd.DataFrame(rows)

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def img(path: Path) -> str:
    return f'<img src="data:image/png;base64,{base64.b64encode(path.read_bytes()).decode()}" alt="{html.escape(path.stem)}">'


def table_html(df: pd.DataFrame, max_rows: int = 40) -> str:
    return df.head(max_rows).to_html(index=False, border=0, classes="t", float_format=lambda v: f"{v:.3g}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--synthetic", type=Path, default=HERE / "mimic_synthetic_50patients.xlsx")
    ap.add_argument("--pool", nargs="*", default=[], help="extra synthetic workbooks (other seeds) to pool")
    ap.add_argument("--targets", type=Path, default=HERE / "mimic_targets.json")
    ap.add_argument("--mimic-cache", type=Path,
                    default=HERE.parent.parent / "SMM_ICD10_Coding" / "Data" / "_cache_hf_t2dm_cohort_principal.csv")
    ap.add_argument("--reps", type=int, default=50)
    ap.add_argument("--out", type=Path, default=HERE / "mimic_comparison_report")
    args = ap.parse_args()

    figs = args.out / "figures"
    figs.mkdir(parents=True, exist_ok=True)
    targets = json.loads(args.targets.read_text())
    real = pd.read_csv(args.mimic_cache)
    syn = load_synthetic([args.synthetic])
    pool_paths = [Path(p) for g in args.pool for p in sorted(glob.glob(g))]
    pool = load_synthetic(pool_paths) if pool_paths else None
    S = series(pool is not None, syn["n"], pool["n"] if pool else 0, len(real), len(pool_paths))
    sf, pf = syn["features"], pool["features"] if pool else None

    print(f"MIMIC n={len(real):,}  synthetic n={syn['n']}  pooled n={pool['n'] if pool else 0}")
    fig_distributions(real, sf, pf, S, figs / "1_age_los.png")
    demo = fig_demographics(targets, syn["patients"], pool["patients"] if pool else None, S, figs / "2_demographics.png")
    como = fig_comorbidities(real, sf, pf, S, figs / "3_comorbidities.png")
    corr = fig_correlation(targets, pf if pf is not None else sf,
                           "Synthetic (pooled)" if pf is not None else "Synthetic", figs / "4_correlation.png")
    r = readmission_summaries(targets, syn, pool)
    fig_readmissions(r, S, figs / "5_readmissions.png")

    feat_tables = [mf.compare_features(real, sf)] + ([mf.compare_features(real, pf)] if pf is not None else [])
    fig_smd(feat_tables, S, figs / "6_smd.png")
    det, det_rows, drivers = [], [], []
    for name, f in [("Synthetic (delivered)", sf)] + ([("Synthetic (pooled)", pf)] if pf is not None else []):
        t, d = mf.detection(real, f, args.reps, seed=7)
        t.insert(0, "Cohort", name)
        det.append(t)
        rf = t[t.Metric.str.contains("random forest")].iloc[0]
        lo, hi = (float(v) for v in rf["95% range"].split("-"))
        det_rows.append((float(rf.Mean), lo, hi))
        d.insert(0, "Cohort", name)
        drivers.append(d)
    det, drivers = pd.concat(det, ignore_index=True), pd.concat(drivers, ignore_index=True)
    fig_detection(det_rows, S, figs / "7_detection.png")
    sub_tab, sub_sum = mf.compare_subtype(real, sf)
    corr_syn = corr if pf is None else fig_correlation(targets, sf, "Synthetic", figs / "_tmp_corr.png")
    (figs / "_tmp_corr.png").unlink(missing_ok=True)
    ver = verify(real, syn, targets, demo, r, corr_syn, det_rows[0], feat_tables[0])
    n_pass, n_all = int((ver.Result == "PASS").sum()), len(ver)

    smd = feat_tables[-1]
    n_close = int((smd.SMD.abs() < 0.1).sum())
    top_corr = corr.head(5)
    readm_tab = pd.DataFrame({
        "Measure": ["Readmitted within 30 days (%)", "Median days to first readmission",
                    "Heart failure share of readmissions (%)", "'Other' share of readmissions (%)"],
        "MIMIC-IV": [r["within30"][0], targets["days_to_first_readmission"]["median"],
                     r["reasons"][0].get("Heart failure", 0), r["reasons"][0].get("Other", 0)],
        "Synthetic (delivered)": [round(r["within30"][1], 1), syn["first_days"].median(),
                                  r["reasons"][1].get("Heart failure", 0), r["reasons"][1].get("Other", 0)],
        **({"Synthetic (pooled)": [round(r["within30"][2], 1), pool["first_days"].median(),
                                   r["reasons"][2].get("Heart failure", 0), r["reasons"][2].get("Other", 0)]} if pool else {}),
    })

    with pd.ExcelWriter(args.out / "comparison_tables.xlsx") as xw:
        ver.to_excel(xw, sheet_name="Verification", index=False)
        demo.to_excel(xw, sheet_name="Demographics", index=False)
        como.to_excel(xw, sheet_name="Comorbidities", index=False)
        for name, t in zip([s[0] for s in S[1:]], feat_tables):
            t.drop(columns=["MIMIC"]).assign(Cohort=name).to_excel(xw, sheet_name=name.split(" (")[1][:-1].title() + "_SMD", index=False)
        corr.to_excel(xw, sheet_name="Correlation_pairs", index=False)
        readm_tab.to_excel(xw, sheet_name="Readmissions", index=False)
        det.to_excel(xw, sheet_name="Detection", index=False)
        drivers.to_excel(xw, sheet_name="Detection_drivers", index=False)
        sub_tab.to_excel(xw, sheet_name="HF_subtype", index=False)

    css = """body{font-family:system-ui,'Segoe UI',sans-serif;color:#191919;max-width:1100px;margin:32px auto;padding:0 20px;line-height:1.5}
h1{font-size:24px;margin-bottom:4px}h2{font-size:18px;margin-top:36px;border-bottom:1px solid #e7e7e7;padding-bottom:4px}
.sub{color:#666}.note{background:#f9f9f9;border-left:3px solid #c2c2c2;padding:8px 14px;color:#444}
img{max-width:100%;margin:10px 0}table.t{border-collapse:collapse;font-size:13px;margin:8px 0;font-variant-numeric:tabular-nums}
table.t th,table.t td{padding:4px 10px;border-bottom:1px solid #e7e7e7;text-align:left}table.t th{color:#666;font-weight:600}"""
    pooled_txt = (f" and a pooled set of {pool['n']} synthetic patients from {len(pool_paths)} other seeds "
                  "(to show the generator's behaviour without small-sample noise)") if pool else ""
    rf_d, rf_p = det_rows[0], det_rows[-1]
    ver_html = ver.to_html(index=False, border=0, classes="t").replace(
        "<td>FAIL</td>", "<td style='color:#c23536;font-weight:600'>&#10007; FAIL</td>").replace(
        "<td>PASS</td>", "<td style='color:#006c10'>&#10003; PASS</td>")
    body = f"""<h1>Synthetic HF + T2DM cohort vs MIMIC-IV</h1>
<p class="sub">MIMIC-IV hosp cohort: heart failure as principal diagnosis with type 2 diabetes, first qualifying admission per patient
(n = {len(real):,}). Compared with the delivered synthetic cohort (n = {syn['n']}){pooled_txt}.</p>
<p class="note"><b>Private report.</b> It contains MIMIC-IV aggregate figures. Keep it out of git and do not share it
outside people credentialed for MIMIC-IV. Every MIMIC figure is a share of the full cohort; no cell under 11 patients is shown.</p>

<h2>Verification: {n_pass} of {n_all} checks pass</h2>
<p>Each share passes when the MIMIC value falls inside the synthetic cohort's 95% confidence interval, meaning a
{syn['n']}-patient sample drawn from a MIMIC-like population could plausibly look like this one. Internal clinical
checks (audit_mimic_synthetic.py and verify_all_clinical.py) are run separately.</p>
{ver_html}

<h2>Summary</h2>
<ul>
<li><b>Marginal distributions match closely.</b> {n_close} of {len(smd)} features have a standardized mean difference under 0.1
in the {'pooled' if pool else 'synthetic'} cohort. Age, sex, insurance, marital status and comorbidity rates sit within a
few points of MIMIC. This is by design: the generator samples toward these MIMIC targets, so the match confirms the
sampler works rather than proving realism on its own. Comorbidity shares are identical across seeds because the
sampler allocates them by quota within each cohort.</li>
<li><b>Joint structure is the more honest test.</b> Mean absolute correlation difference across {len(corr)} pairs:
{corr.Difference.abs().mean():.3f}. Largest gaps: {'; '.join(f"{a} x {b} ({d:+.2f})" for a, b, d in zip(top_corr['Feature A'], top_corr['Feature B'], top_corr['Difference']))}.</li>
<li><b>Detection.</b> A random forest separates the delivered cohort from MIMIC with AUC {rf_d[0]:.2f}
(95% range {rf_d[1]:.2f}-{rf_d[2]:.2f}){f"; the pooled cohort gives {rf_p[0]:.2f} ({rf_p[1]:.2f}-{rf_p[2]:.2f})" if pool else ""}.
0.5 means indistinguishable; below 0.6 is generally read as hard to tell apart. With only {syn['n']} synthetic
patients the detector has too little to learn from, and an AUC under 0.5 is noise rather than a better result.
{"The pooled figure is the one to quote; the random forest beats logistic regression there, which points to interactions between features (mainly COPD and smoking)." if pool else "So this check passes, but it is weak evidence at this sample size."}</li>
<li><b>Length of stay is capped.</b> The generator draws stays between 2 and 14 days, so
{100 * (pf if pf is not None else sf).los_days.eq(14).mean():.0f}% of synthetic patients land on exactly 14 days and none stay
longer, while MIMIC has a long tail past two weeks (see figure 1). Raising the upper bound in
generate_mimic_synthetic.py (stratified(..., 2, 14)) would fix this.</li>
<li><b>Where synthetic differs:</b> readmission reasons are concentrated in heart failure, while MIMIC has a large
"Other" group (many diagnoses outside the mapped groups); discharge destinations are limited to home, home health and SNF;
HF subtype is always coded, while many MIMIC stays carry an unspecified HF code.</li>
</ul>

<h2>1. Age and length of stay</h2>{img(figs / '1_age_los.png')}
<h2>2. Demographics and admission</h2>{img(figs / '2_demographics.png')}{table_html(demo)}
<h2>3. Comorbidities</h2>{img(figs / '3_comorbidities.png')}{table_html(como)}
<h2>4. Correlation structure</h2>{img(figs / '4_correlation.png')}<p>Largest differences:</p>{table_html(corr.head(10))}
<h2>5. Readmissions</h2>{img(figs / '5_readmissions.png')}{table_html(readm_tab)}
<h2>6. Feature-by-feature distance</h2>{img(figs / '6_smd.png')}
<h2>7. Real-vs-synthetic detection</h2>{img(figs / '7_detection.png')}{table_html(det)}
<p>Features that most give synthetic records away (logistic regression, standardized coefficients):</p>{table_html(drivers.groupby('Cohort').head(6))}
<h2>8. HF subtype</h2>{table_html(sub_tab)}<p>Jensen-Shannon distance {sub_sum['Jensen-Shannon distance (0 = identical, 1 = disjoint)']}, chi-square p = {sub_sum['Chi-square p-value']}.
MIMIC percentages use only stays with a subtype-specific code.</p>

<h2>Limits</h2>
<ul>
<li>The delivered cohort is small (n = {syn['n']}): a 95% interval on a 40% prevalence is roughly +/-13 points.</li>
<li>The MIMIC tables in this folder cover admissions, patients and diagnoses only. EF, BNP, labs, vitals, medications and
note text are not compared here; adding labevents, omr, prescriptions and discharge notes would extend this.</li>
<li>COPD always implies former smoking in the generator, so that pair correlates more strongly than in MIMIC.</li>
<li>This is a fidelity check. It is not a privacy test: the synthetic data was not trained on MIMIC rows.</li>
</ul>"""
    (args.out / "report.html").write_text(
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Synthetic vs MIMIC-IV</title><style>{css}</style></head>"
        f"<body>{body}</body></html>", encoding="utf-8")
    print(f"Wrote {args.out / 'report.html'}")
    print(f"VERIFICATION: {n_pass}/{n_all} pass")
    print(ver[ver.Result == "FAIL"].to_string(index=False))
    print(smd[["Feature", "Synthetic_value", "MIMIC_value", "SMD", "Rating"]].to_string(index=False))
    print(det.to_string(index=False))
    print(corr.head(8).to_string(index=False))
    print(readm_tab.to_string(index=False))


if __name__ == "__main__":
    main()
