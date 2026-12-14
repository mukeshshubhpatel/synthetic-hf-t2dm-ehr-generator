"""Cohort-level target distributions from MIMIC-IV for the synthetic generator.

Builds the same HF + T2DM cohort as ../mimic_fidelity_check.py
(first qualifying admission per patient) and writes ONLY aggregate percentages to
mimic_targets.json. Categories with fewer than 11 patients are merged into "Other"
(MIMIC data use agreement). No patient-level rows leave this script.

Usage: python profile_mimic_targets.py --mimic-dir <path to MIMIC-IV hosp CSVs>
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mimic_fidelity_check as mf  # noqa: E402

MIN_CELL = 11


def dist(series: pd.Series) -> dict:
    """Percent per category; small cells pooled into Other."""
    counts = series.fillna("UNKNOWN").astype(str).str.strip().replace("", "UNKNOWN").value_counts()
    small = counts[counts < MIN_CELL]
    counts = counts[counts >= MIN_CELL]
    if small.sum():
        counts["Other (small cells pooled)"] = counts.get("Other (small cells pooled)", 0) + small.sum()
    total = counts.sum()
    return {k: round(100 * v / total, 1) for k, v in counts.sort_values(ascending=False).items()}


def numeric(x: pd.Series) -> dict:
    q = x.quantile([0.1, 0.25, 0.5, 0.75, 0.9])
    return {"mean": round(x.mean(), 1), "sd": round(x.std(), 1), "p10": q[0.1], "p25": q[0.25],
            "median": q[0.5], "p75": q[0.75], "p90": q[0.9]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mimic-dir", type=Path, default=Path("../../SMM_ICD10_Coding/Data"))
    ap.add_argument("--out", type=Path, default=Path("mimic_targets.json"))
    args = ap.parse_args()
    d = args.mimic_dir

    adm = pd.read_csv(d / "admissions.csv", parse_dates=["admittime", "dischtime"])
    pts = pd.read_csv(d / "patients.csv", usecols=["subject_id", "gender", "anchor_age", "anchor_year", "dod"])
    dx = pd.read_csv(d / "diagnoses_icd.csv", usecols=["subject_id", "hadm_id", "seq_num", "icd_code", "icd_version"],
                     dtype={"icd_code": str})
    dx["icd_code"] = dx.icd_code.astype(str).str.strip().str.upper().str.replace(".", "", regex=False)
    dx["icd_version"] = dx.icd_version.astype(int)
    dx["key"] = dx.icd_version.astype(str) + "_" + dx.icd_code
    idx = mf.CodeIndex(dx)

    keep = idx.hadms(*mf.HF, principal_only=True) & idx.hadms((), mf.T2DM_10, rx9=mf.T2DM_9_REGEX)
    a = adm[adm.hadm_id.isin(keep)].merge(pts, on="subject_id", how="left")
    a["age"] = a.anchor_age + (a.admittime.dt.year - a.anchor_year)
    a["los_days"] = (a.dischtime.dt.normalize() - a.admittime.dt.normalize()).dt.days
    a = a[(a.age >= 18) & ~a.admission_type.isin(["ELECTIVE", "SURGICAL SAME DAY ADMISSION"])
          & (a.los_days >= 1) & (a.hospital_expire_flag == 0)
          & ~a.hadm_id.isin(idx.hadms(*mf.ESRD)) & ~a.hadm_id.isin(idx.hadms(*mf.LVAD_TX))]
    a = a.sort_values("admittime").drop_duplicates("subject_id")
    n = len(a)

    # Encounters: all hospital admissions of cohort patients, and those within 1 year after the index stay.
    allc = adm[adm.subject_id.isin(a.subject_id)][["subject_id", "admittime"]]
    idx_time = a.set_index("subject_id").admittime
    total_adm = allc.groupby("subject_id").size()
    after = allc[allc.admittime > allc.subject_id.map(idx_time)]
    within1y = after[after.admittime <= after.subject_id.map(idx_time) + pd.Timedelta(days=365)]
    readmit_1y = within1y.groupby("subject_id").size().reindex(a.subject_id, fill_value=0)
    bucket = lambda s: s.clip(upper=5).map(lambda v: "5+" if v >= 5 else str(v))

    hadm = a.hadm_id.values
    comorb = {name: round(100 * np.isin(hadm, list(idx.hadms(p9, p10))).mean(), 1)
              for name, (p9, p10) in mf.COMORBIDITIES.items()}

    # Time to first readmission, and readmission principal-diagnosis groups (aggregate shares only).
    first_re = after.groupby("subject_id").admittime.min() - after.groupby("subject_id").subject_id.first().map(idx_time)
    days_first = first_re.dt.days[first_re.dt.days <= 365].astype(float)
    within30 = (first_re.dt.days <= 30).reindex(a.subject_id, fill_value=False).mean()
    re_adm = adm[adm.subject_id.isin(a.subject_id)][["subject_id", "hadm_id", "admittime"]]
    re_adm = re_adm[re_adm.admittime > re_adm.subject_id.map(idx_time)]
    re_adm = re_adm[re_adm.admittime <= re_adm.subject_id.map(idx_time) + pd.Timedelta(days=365)]
    pdx = dx[(dx.seq_num == 1) & dx.hadm_id.isin(re_adm.hadm_id)]
    hf_hadm = idx.hadms(*mf.HF, principal_only=True)

    def group(row):
        c, v = row.icd_code, row.icd_version
        if row.hadm_id in hf_hadm:
            return "Heart failure"
        rules10 = [("Pneumonia", ("J12", "J13", "J14", "J15", "J16", "J17", "J18", "J69")), ("Sepsis or UTI", ("A40", "A41", "N390", "N10")),
                   ("Acute kidney injury", ("N17",)), ("COPD or asthma exacerbation", ("J44", "J45")),
                   ("Diabetes complication", ("E11", "E16", "E87")), ("Arrhythmia", ("I47", "I48", "I49")),
                   ("Coronary event", ("I20", "I21", "I22", "I24", "I25")), ("GI bleed", ("K92", "K25", "K26", "K57", "K62")),
                   ("Fall or injury", tuple("ST"))]
        rules9 = [("Pneumonia", ("480", "481", "482", "483", "485", "486", "507")), ("Sepsis or UTI", ("038", "99591", "5990")),
                  ("Acute kidney injury", ("584",)), ("COPD or asthma exacerbation", ("491", "493")),
                  ("Diabetes complication", ("250", "251", "276")), ("Arrhythmia", ("427",)),
                  ("Coronary event", ("410", "411", "413", "414")), ("GI bleed", ("578", "531", "532", "562")),
                  ("Fall or injury", tuple("89"))]
        for name, pre in (rules10 if v == 10 else rules9):
            if c.startswith(pre):
                return name
        return "Other"
    reasons = pdx.apply(group, axis=1)

    # Correlation (phi) among age, sex and comorbidity flags: an aggregate matrix used to correlate synthetic flags.
    flags = pd.DataFrame({"age": a.age.astype(float).values, "female": (a.gender == "F").astype(int).values})
    for name, (p9, p10) in mf.COMORBIDITIES.items():
        flags[name] = np.isin(hadm, list(idx.hadms(p9, p10))).astype(int)
    corr = flags.corr().round(3)

    targets = {
        "source": "MIMIC-IV hosp, HF principal dx + T2DM, first qualifying admission per patient",
        "n_patients": int(n),
        "age": numeric(a.age.astype(float)),
        "los_days": numeric(a.los_days.astype(float)),
        "sex": dist(a.gender),
        "race": dist(a.race),
        "insurance": dist(a.insurance),
        "language": dist(a.language),
        "marital_status": dist(a.marital_status),
        "admission_type": dist(a.admission_type),
        "admission_location": dist(a.admission_location),
        "discharge_location": dist(a.discharge_location),
        "admit_year_group": dist(pd.Series(["2008-2022 (shifted dates)"] * n)),
        "hospital_admissions_per_patient": dist(bucket(total_adm.reindex(a.subject_id).fillna(1).astype(int))),
        "readmissions_within_1y": dist(bucket(readmit_1y)),
        "comorbidity_pct": comorb,
        "readmit_within_30d_pct": round(100 * within30, 1),
        "days_to_first_readmission": numeric(days_first),
        "readmission_reason": dist(reasons),
        "correlation": {"columns": list(corr.columns), "matrix": corr.values.tolist()},
    }
    args.out.write_text(json.dumps(targets, indent=2, default=float))
    print(json.dumps(targets, indent=2, default=float))


if __name__ == "__main__":
    main()
