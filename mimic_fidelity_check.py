"""
Compare the synthetic HF + T2DM cohort with a real MIMIC-IV cohort (statistical fidelity).

What it does
------------
1. Builds a real comparison cohort from MIMIC-IV (hosp module):
   adults admitted with heart failure as the principal diagnosis who also carry a type 2 diabetes code,
   using the same exclusions as the synthetic cohort (ESRD / dialysis, LVAD / heart transplant,
   in-hospital death, stay shorter than one calendar day, elective admissions). First qualifying
   admission per patient.
2. Maps both cohorts to the same feature set: age, sex, length of stay, HF subtype and 15 comorbidities
   (MIMIC from ICD-9/ICD-10 codes, synthetic from the Patients sheet).
3. Compares them:
     - per feature: prevalence / mean, standardized mean difference (SMD), KS test, Wasserstein distance,
       Fisher exact test, Jensen-Shannon distance for HF subtype
     - whole-record: real-vs-synthetic detection (logistic regression and random forest, cross-validated
       AUC on repeated size-matched MIMIC samples) and propensity mean-squared error (pMSE),
       plus which features give the synthetic data away
     - correlation structure: pairwise correlation differences
   These are the same families of metrics Synthcity reports; if Synthcity is installed it is run as well.
4. Writes an Excel report and prints a summary.

Only cohort-level numbers are printed or written; counts below 11 are suppressed, as the MIMIC data use
agreement requires. The optional cache file holds row-level MIMIC-derived data and is written next to the
MIMIC files: do not share it.

Not checked here (these MIMIC tables are not in the folder): EF, BNP, labs, vitals, medications, notes.
Add labevents / omr / prescriptions / discharge notes to extend the comparison.

Anonymeter is not used: it measures re-identification risk against the real data a generator was trained on.
This synthetic cohort was not generated from MIMIC, so there is nothing for it to measure.

Usage
-----
    python mimic_fidelity_check.py
    python mimic_fidelity_check.py --synthetic synthetic_hf_cohort_70patients_v2.xlsx \
        --mimic-dir ../SMM_ICD10_Coding/Data --hf-any-position --reps 100 --out report.xlsx
"""
from __future__ import annotations

import argparse
import math
import re
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats
from scipy.spatial.distance import jensenshannon
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore", category=RuntimeWarning)

HERE = Path(__file__).resolve().parent
DEFAULT_SYNTHETIC = HERE / "synthetic_hf_cohort_70patients_v2.xlsx"
DEFAULT_MIMIC = HERE.parent / "SMM_ICD10_Coding" / "Data"
SMALL_CELL = 11  # MIMIC / PhysioNet small-cell rule

# ---------------------------------------------------------------------------
# ICD code sets: (ICD-9 prefixes, ICD-10 prefixes); codes are compared without dots
# ---------------------------------------------------------------------------
HF = (("428", "40201", "40211", "40291", "40401", "40403", "40411", "40413", "40491", "40493"),
      ("I50", "I110", "I130", "I132"))
T2DM_10 = ("E11",)
T2DM_9_REGEX = r"^250\d[02]"  # 250.x0 / 250.x2 = type 2 or unspecified type
ESRD = (("5856", "V4511", "V560", "V5631", "V5632", "V568", "40301", "40311", "40391",
         "40402", "40403", "40412", "40413", "40492", "40493"),
        ("N186", "Z992", "Z4901", "Z4902", "Z4931", "Z4932", "I120", "I1311", "I132"))
LVAD_TX = (("V4321", "V421", "99683"), ("Z95811", "Z941", "T862"))
HF_SUBTYPE = {
    "HFrEF": (("4282",), ("I502",)),
    "HFpEF": (("4283",), ("I503",)),
    "HFmrEF/combined": (("4284",), ("I504",)),
}
COMORBIDITIES = {
    "atrial_fibrillation": (("42731", "42732"), ("I48",)),
    "ckd_any": (("5851", "5852", "5853", "5854", "5855", "5859"), ("N181", "N182", "N183", "N184", "N185", "N189")),
    "ckd_stage4_5": (("5854", "5855"), ("N184", "N185")),
    "cad": (("410", "411", "412", "413", "414"), ("I20", "I21", "I22", "I23", "I24", "I25")),
    "prior_mi": (("412",), ("I252",)),
    "pad": (("4402", "4439"), ("I702", "I739")),
    "copd": (("491", "492", "496"), ("J43", "J44")),
    "prior_stroke": (("V1254", "438"), ("Z8673", "I69")),
    "obesity": (("2780", "V853", "V854"), ("E66", "Z683", "Z684")),
    "dyslipidemia": (("272",), ("E78",)),
    "anemia": (("280", "281", "282", "283", "284", "285"),
               tuple(f"D{n}" for n in (50, 51, 52, 53, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64))),
    "gout": (("274",), ("M10", "M1A")),
    "osa": (("32723",), ("G4733",)),
    "hypertension": (("401", "402", "403", "404", "405"), ("I10", "I11", "I12", "I13", "I15", "I16")),
    "ever_smoker": (("3051", "V1582"), ("F17", "Z87891", "Z720")),
}
NUMERIC = ["age", "los_days"]
BINARY = ["female"] + list(COMORBIDITIES)
FEATURES = NUMERIC + BINARY

# Synthetic comorbidity tokens -> feature
SYN_TOKENS = {
    "atrial_fibrillation": {"atrial fibrillation"},
    "ckd_any": {"ckd 1", "ckd 2", "ckd 3a", "ckd 3b", "ckd 4", "ckd 5"},
    "ckd_stage4_5": {"ckd 4", "ckd 5"},
    "cad": {"cad", "prior mi"},
    "prior_mi": {"prior mi"},
    "pad": {"pad"},
    "copd": {"copd"},
    "prior_stroke": {"prior stroke"},
    "obesity": {"obesity"},
    "dyslipidemia": {"dyslipidemia"},
    "anemia": {"anemia"},
    "gout": {"gout"},
    "osa": {"osa"},
    "hypertension": {"htn"},
}


# ---------------------------------------------------------------------------
# MIMIC cohort
# ---------------------------------------------------------------------------
def _prefix_regex(prefixes) -> str:
    return "^(?:" + "|".join(re.escape(p) for p in prefixes) + ")"


class CodeIndex:
    """Matches code sets on the unique (version, code) pairs, then maps back to admissions."""

    def __init__(self, dx: pd.DataFrame):
        self.dx = dx
        self.uniq = dx[["icd_version", "icd_code", "key"]].drop_duplicates("key").reset_index(drop=True)

    def keys(self, p9=(), p10=(), rx9: str | None = None) -> set:
        u = self.uniq
        m = pd.Series(False, index=u.index)
        v9 = u.icd_version == 9
        if p9:
            m |= v9 & u.icd_code.str.match(_prefix_regex(p9))
        if rx9:
            m |= v9 & u.icd_code.str.match(rx9)
        if p10:
            m |= ~v9 & u.icd_code.str.match(_prefix_regex(p10))
        return set(u.key[m])

    def hadms(self, p9=(), p10=(), rx9=None, principal_only=False) -> set:
        rows = self.dx.key.isin(self.keys(p9, p10, rx9))
        if principal_only:
            rows &= self.dx.seq_num == 1
        return set(self.dx.hadm_id[rows].unique())


def build_mimic_cohort(mimic_dir: Path, principal_only: bool) -> tuple[pd.DataFrame, list]:
    print(f"Reading MIMIC-IV tables from {mimic_dir} ...")
    adm = pd.read_csv(mimic_dir / "admissions.csv",
                      usecols=["subject_id", "hadm_id", "admittime", "dischtime", "admission_type",
                               "hospital_expire_flag"],
                      parse_dates=["admittime", "dischtime"])
    pts = pd.read_csv(mimic_dir / "patients.csv", usecols=["subject_id", "gender", "anchor_age", "anchor_year"])
    dx = pd.read_csv(mimic_dir / "diagnoses_icd.csv",
                     usecols=["subject_id", "hadm_id", "seq_num", "icd_code", "icd_version"],
                     dtype={"icd_code": str})
    dx["icd_code"] = dx.icd_code.astype(str).str.strip().str.upper().str.replace(".", "", regex=False)
    dx["icd_version"] = dx.icd_version.astype(int)
    dx["key"] = dx.icd_version.astype(str) + "_" + dx.icd_code
    idx = CodeIndex(dx)

    flow = [("All MIMIC-IV admissions", len(adm))]
    hf = idx.hadms(*HF, principal_only=principal_only)
    flow.append(("Heart failure " + ("as principal diagnosis" if principal_only else "coded in any position"), len(hf)))
    t2 = idx.hadms((), T2DM_10, rx9=T2DM_9_REGEX)
    keep = hf & t2
    flow.append(("... and type 2 diabetes coded", len(keep)))

    a = adm[adm.hadm_id.isin(keep)].merge(pts, on="subject_id", how="left")
    a["age"] = a.anchor_age + (a.admittime.dt.year - a.anchor_year)
    a["los_days"] = (a.dischtime.dt.normalize() - a.admittime.dt.normalize()).dt.days

    def step(label, mask):
        nonlocal a
        a = a[mask]
        flow.append((label, len(a)))

    step("Age >= 18", a.age >= 18)
    step("Non-elective admission", ~a.admission_type.isin(["ELECTIVE", "SURGICAL SAME DAY ADMISSION"]))
    step("Length of stay >= 1 calendar day", a.los_days >= 1)
    step("Discharged alive", a.hospital_expire_flag == 0)
    step("No ESRD / dialysis", ~a.hadm_id.isin(idx.hadms(*ESRD)))
    step("No LVAD / heart transplant", ~a.hadm_id.isin(idx.hadms(*LVAD_TX)))
    a = a.sort_values("admittime").drop_duplicates("subject_id")
    flow.append(("First qualifying admission per patient (final cohort)", len(a)))

    out = pd.DataFrame({"age": a.age.astype(float).values, "los_days": a.los_days.astype(float).values,
                        "female": (a.gender == "F").astype(int).values})
    hadm = a.hadm_id.values
    for name, (p9, p10) in COMORBIDITIES.items():
        out[name] = np.isin(hadm, list(idx.hadms(p9, p10))).astype(int)
    sub = {k: np.isin(hadm, list(idx.hadms(*v))) for k, v in HF_SUBTYPE.items()}
    out["hf_subtype"] = np.select(
        [sub["HFmrEF/combined"] | (sub["HFrEF"] & sub["HFpEF"]), sub["HFrEF"], sub["HFpEF"]],
        ["HFmrEF/combined", "HFrEF", "HFpEF"], default="Unspecified")
    return out, flow


# ---------------------------------------------------------------------------
# Synthetic cohort
# ---------------------------------------------------------------------------
def synthetic_features(path: Path) -> pd.DataFrame:
    p = pd.read_excel(path, "Patients", keep_default_na=False)
    tokens = p.Comorbidities.astype(str).str.lower().apply(
        lambda s: {t.strip() for t in re.split(r"[;,]", s) if t.strip()})
    out = pd.DataFrame({"age": p.Age.astype(float), "los_days": p.LOS_days.astype(float),
                        "female": (p.Sex.str.upper() == "F").astype(int)})
    for name, toks in SYN_TOKENS.items():
        out[name] = tokens.apply(lambda s, toks=toks: int(bool(s & toks)))
    out["cad"] = (out.cad.astype(bool) | (p.HF_Type == "HFrEF (ischemic)")).astype(int)  # ischemic CM is I25.5
    out["ever_smoker"] = (~p.Smoking_Status.str.lower().str.startswith("never")).astype(int)
    out["hf_subtype"] = p.HF_Type.map(lambda t: "HFrEF" if t.startswith("HFrEF") else
                                      "HFmrEF/combined" if t == "HFmrEF" else t)
    return out


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
def rating(smd: float) -> str:
    s = abs(smd)
    return "close" if s < 0.1 else "acceptable" if s < 0.2 else "differs" if s < 0.5 else "differs strongly"


def masked(n: int) -> str | int:
    return f"<{SMALL_CELL}" if 0 < n < SMALL_CELL else n


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return float("nan"), float("nan")
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - h, c + h


def compare_features(real: pd.DataFrame, syn: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for f in NUMERIC:
        r, s = real[f].astype(float), syn[f].astype(float)
        pooled = math.sqrt((r.var(ddof=1) + s.var(ddof=1)) / 2) or 1.0
        smd = (s.mean() - r.mean()) / pooled
        ks = stats.ks_2samp(s, r)
        rows.append({
            "Feature": f, "Kind": "numeric",
            "Synthetic": f"mean {s.mean():.1f} (SD {s.std():.1f}); median {s.median():.0f} [IQR {s.quantile(.25):.0f}-{s.quantile(.75):.0f}]",
            "MIMIC": f"mean {r.mean():.1f} (SD {r.std():.1f}); median {r.median():.0f} [IQR {r.quantile(.25):.0f}-{r.quantile(.75):.0f}]",
            "Synthetic_value": round(s.mean(), 2), "MIMIC_value": round(r.mean(), 2),
            "SMD": round(smd, 3), "Rating": rating(smd),
            "Test": "Kolmogorov-Smirnov", "Statistic": round(ks.statistic, 3), "p_value": ks.pvalue,
            "Wasserstein_per_SD": round(stats.wasserstein_distance(s, r) / (r.std() or 1), 3),
        })
    for f in BINARY:
        ks_, n_s = int(syn[f].sum()), len(syn)
        kr, n_r = int(real[f].sum()), len(real)
        ps, pr = ks_ / n_s, kr / n_r
        denom = math.sqrt((ps * (1 - ps) + pr * (1 - pr)) / 2)
        smd = (ps - pr) / denom if denom else 0.0
        lo, hi = wilson(ks_, n_s)
        small = 0 < kr < SMALL_CELL or 0 < n_r - kr < SMALL_CELL
        rows.append({
            "Feature": f, "Kind": "binary",
            "Synthetic": f"{ks_}/{n_s} = {100 * ps:.1f}% (95% CI {100 * lo:.1f}-{100 * hi:.1f})",
            "MIMIC": "suppressed (<11)" if small else f"{kr}/{n_r} = {100 * pr:.1f}%",
            "Synthetic_value": round(100 * ps, 1), "MIMIC_value": None if small else round(100 * pr, 1),
            "SMD": round(smd, 3), "Rating": rating(smd),
            "Test": "Fisher exact", "Statistic": None,
            "p_value": stats.fisher_exact([[ks_, n_s - ks_], [kr, n_r - kr]]).pvalue,
            "Wasserstein_per_SD": None,
        })
    df = pd.DataFrame(rows)
    df["p_value"] = df.p_value.map(lambda p: float(f"{p:.3g}"))
    return df


def compare_subtype(real: pd.DataFrame, syn: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    cats = ["HFrEF", "HFmrEF/combined", "HFpEF"]
    rc_all = real.hf_subtype.value_counts()
    rc = np.array([rc_all.get(c, 0) for c in cats])
    sc = np.array([(syn.hf_subtype == c).sum() for c in cats])
    rows = []
    for c, r, s in zip(cats, rc, sc):
        rows.append({"HF subtype": c, "Synthetic n": s, "Synthetic %": round(100 * s / sc.sum(), 1),
                     "MIMIC n (subtype coded)": masked(int(r)),
                     "MIMIC % of coded": round(100 * r / rc.sum(), 1) if r >= SMALL_CELL else None})
    unspec = int(rc_all.get("Unspecified", 0))
    rows.append({"HF subtype": "Unspecified (ICD I50.9 etc.)", "Synthetic n": 0, "Synthetic %": 0.0,
                 "MIMIC n (subtype coded)": masked(unspec),
                 "MIMIC % of coded": f"{100 * unspec / len(real):.1f}% of all MIMIC patients; excluded from the comparison"})
    chi = stats.chi2_contingency(np.vstack([sc, rc]))
    summary = {"Jensen-Shannon distance (0 = identical, 1 = disjoint)": round(float(jensenshannon(sc / sc.sum(), rc / rc.sum(), base=2)), 3),
               "Chi-square p-value": float(f"{chi.pvalue:.3g}")}
    return pd.DataFrame(rows), summary


def auc_label(a: float) -> str:
    return ("hard to tell apart" if a < 0.6 else "some differences" if a < 0.7
            else "clearly distinguishable" if a < 0.8 else "easily distinguishable")


def detection(real: pd.DataFrame, syn: pd.DataFrame, reps: int, seed: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    n = len(syn)
    res = {"logistic": [], "random_forest": [], "pmse": []}
    coefs = []
    Xs = syn[FEATURES].to_numpy(float)
    for r in range(reps):
        idx = rng.choice(len(real), size=min(n, len(real)), replace=False)
        X = np.vstack([real.iloc[idx][FEATURES].to_numpy(float), Xs])
        y = np.r_[np.zeros(len(idx)), np.ones(n)]
        cv = StratifiedKFold(5, shuffle=True, random_state=r)
        lr = make_pipeline(StandardScaler(), LogisticRegression(max_iter=5000))
        p = cross_val_predict(lr, X, y, cv=cv, method="predict_proba")[:, 1]
        res["logistic"].append(roc_auc_score(y, p))
        res["pmse"].append(float(np.mean((p - y.mean()) ** 2)))
        rf = RandomForestClassifier(n_estimators=200, min_samples_leaf=3, random_state=r, n_jobs=-1)
        p2 = cross_val_predict(rf, X, y, cv=cv, method="predict_proba")[:, 1]
        res["random_forest"].append(roc_auc_score(y, p2))
        lr.fit(X, y)
        coefs.append(lr[-1].coef_[0])
    rows = []
    for name, label in (("logistic", "Detection AUC, logistic regression"),
                        ("random_forest", "Detection AUC, random forest"),
                        ("pmse", "pMSE (0 = indistinguishable, 0.25 = fully separable)")):
        v = np.array(res[name])
        rows.append({"Metric": label, "Mean": round(v.mean(), 3),
                     "95% range": f"{np.percentile(v, 2.5):.3f}-{np.percentile(v, 97.5):.3f}",
                     "Interpretation": auc_label(v.mean()) if name != "pmse" else
                     "below 0.02 is good; above 0.05 means the records are easy to tell apart"})
    c = np.array(coefs)
    drivers = pd.DataFrame({"Feature": FEATURES, "Mean standardized coefficient": c.mean(0).round(3)})
    drivers["Direction"] = np.where(drivers["Mean standardized coefficient"] > 0,
                                    "higher / more common in synthetic", "higher / more common in MIMIC")
    drivers = drivers.reindex(drivers["Mean standardized coefficient"].abs().sort_values(ascending=False).index)
    return pd.DataFrame(rows), drivers.reset_index(drop=True)


def correlation_diff(real: pd.DataFrame, syn: pd.DataFrame) -> tuple[pd.DataFrame, float]:
    cr, cs = real[FEATURES].corr(), syn[FEATURES].corr()
    rows = []
    for i, a in enumerate(FEATURES):
        for b in FEATURES[i + 1:]:
            if pd.notna(cr.loc[a, b]) and pd.notna(cs.loc[a, b]):
                rows.append({"Feature A": a, "Feature B": b, "Synthetic r": round(cs.loc[a, b], 3),
                             "MIMIC r": round(cr.loc[a, b], 3), "Difference": round(cs.loc[a, b] - cr.loc[a, b], 3)})
    df = pd.DataFrame(rows)
    df = df.reindex(df.Difference.abs().sort_values(ascending=False).index).reset_index(drop=True)
    return df, round(float(df.Difference.abs().mean()), 3)


def run_synthcity(real: pd.DataFrame, syn: pd.DataFrame) -> tuple[pd.DataFrame | None, str]:
    try:
        from synthcity.metrics import Metrics
        from synthcity.plugins.core.dataloader import GenericDataLoader
    except Exception as exc:  # not installed / incompatible Python
        return None, f"Synthcity not run ({type(exc).__name__}). It needs Python <= 3.11; built-in metrics were used instead."
    try:
        r = real[FEATURES].sample(min(len(real), 2000), random_state=0).reset_index(drop=True)
        res = Metrics.evaluate(GenericDataLoader(r), GenericDataLoader(syn[FEATURES].reset_index(drop=True)),
                               metrics={"stats": ["jensenshannon_dist", "wasserstein_dist", "alpha_precision", "prdc"],
                                        "detection": ["detection_xgb", "detection_mlp"]})
        return res.reset_index(), "Synthcity metrics computed."
    except Exception as exc:
        return None, f"Synthcity failed: {exc}"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--synthetic", type=Path, default=DEFAULT_SYNTHETIC)
    ap.add_argument("--mimic-dir", type=Path, default=DEFAULT_MIMIC)
    ap.add_argument("--hf-any-position", action="store_true",
                    help="accept a heart-failure code in any diagnosis position (default: principal diagnosis)")
    ap.add_argument("--reps", type=int, default=50, help="repeated MIMIC samples for the detection test")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--no-cache", action="store_true", help="rebuild the MIMIC cohort instead of using the cache")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    mode = "any" if args.hf_any_position else "principal"
    cache = args.mimic_dir / f"_cache_hf_t2dm_cohort_{mode}.csv"
    flow_cache = args.mimic_dir / f"_cache_hf_t2dm_flow_{mode}.csv"
    if cache.exists() and flow_cache.exists() and not args.no_cache:
        real = pd.read_csv(cache)
        flow = list(pd.read_csv(flow_cache).itertuples(index=False, name=None))
        print(f"Using cached MIMIC cohort ({cache.name}); --no-cache to rebuild.")
    else:
        real, flow = build_mimic_cohort(args.mimic_dir, principal_only=not args.hf_any_position)
        real.to_csv(cache, index=False)
        pd.DataFrame(flow, columns=["Step", "Admissions"]).to_csv(flow_cache, index=False)
    syn = synthetic_features(args.synthetic)

    flow_df = pd.DataFrame([(s, masked(int(n))) for s, n in flow], columns=["Step", "Admissions / patients"])
    features = compare_features(real, syn)
    subtype, subtype_summary = compare_subtype(real, syn)
    det, drivers = detection(real, syn, args.reps, args.seed)
    corr, corr_mad = correlation_diff(real, syn)
    sc_df, sc_msg = run_synthcity(real, syn)

    counts = features.Rating.value_counts()
    summary = pd.DataFrame([
        ("Synthetic file", args.synthetic.name),
        ("Synthetic patients", len(syn)),
        ("MIMIC-IV comparison patients", masked(len(real))),
        ("HF definition", "principal diagnosis" if mode == "principal" else "any diagnosis position"),
        ("Features close (|SMD| < 0.1)", int(counts.get("close", 0))),
        ("Features acceptable (0.1-0.2)", int(counts.get("acceptable", 0))),
        ("Features that differ (0.2-0.5)", int(counts.get("differs", 0))),
        ("Features that differ strongly (>= 0.5)", int(counts.get("differs strongly", 0))),
        *[(k, v) for k, v in subtype_summary.items()],
        *[(r.Metric, f"{r.Mean} ({r.Interpretation})") for r in det.itertuples()],
        ("Mean absolute correlation difference", corr_mad),
        ("Synthcity", sc_msg),
    ], columns=["Item", "Value"])
    notes = pd.DataFrame({"Note": [
        "MIMIC comorbidities come from billing codes, which under-record chronic conditions such as obesity, CKD and "
        "smoking; the synthetic comorbidities read like a clinician's problem list. Lower MIMIC prevalence for these "
        "is expected, not necessarily a synthetic-data error.",
        "MIMIC-IV is one Boston academic centre (2008-2022). It is a reference, not ground truth for every hospital.",
        "ICD I50.4 (combined systolic and diastolic) is used as the closest code for HFmrEF; it is not an exact match.",
        "The synthetic cohort requires IV loop diuretics; MIMIC prescriptions/EMAR are not in this folder, so that "
        "criterion is not applied to MIMIC.",
        "With 70 synthetic patients, small differences cannot be detected; read SMD (effect size) rather than p-values.",
        "Not compared (tables not available): EF, BNP, labs, vitals, medications, note text.",
        "Anonymeter was not run: the synthetic data was not generated from MIMIC, so re-identification risk does not apply.",
        f"Counts below {SMALL_CELL} are suppressed per the MIMIC data use agreement.",
    ]})

    out = args.out or HERE / f"mimic_fidelity_report_{args.synthetic.stem}.xlsx"
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        sheets = {"Summary": summary, "Cohort_Flow": flow_df, "Features": features, "HF_Subtype": subtype,
                  "Detection": det, "Detection_Drivers": drivers, "Correlations": corr, "Notes": notes}
        if sc_df is not None:
            sheets["Synthcity"] = sc_df
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            for col in ws.columns:
                width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 90)

    pd.set_option("display.width", 200)
    print("\nMIMIC-IV cohort flow:")
    print(flow_df.to_string(index=False))
    print("\nFeature comparison:")
    print(features[["Feature", "Synthetic_value", "MIMIC_value", "SMD", "Rating", "p_value"]].to_string(index=False))
    print("\nHF subtype:")
    print(subtype.to_string(index=False))
    print("\n" + summary.to_string(index=False))
    print("\nTop detection drivers:")
    print(drivers.head(6).to_string(index=False))
    print(f"\nReport written to {out}")


if __name__ == "__main__":
    main()
