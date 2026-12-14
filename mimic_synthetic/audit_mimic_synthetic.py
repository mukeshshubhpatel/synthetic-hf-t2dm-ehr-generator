"""Audit a MIMIC-shaped synthetic workbook.

1. Index stay: runs the original v2 audit (../audit_cohort_v2.py), which
   was written for one admission per patient, on a copy of the workbook that holds only
   the index-stay encounters.
2. Readmissions: independent checks of every readmission against the Admissions sheet,
   the notes, and the patient's state at the previous discharge.

Usage: python audit_mimic_synthetic.py mimic_synthetic_50patients.xlsx
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
V2 = HERE.parent
sys.path.insert(0, str(V2))
import EHR_synth_dec_1_v2 as g  # noqa: E402


def index_view(path: Path, out: Path, adm: pd.DataFrame) -> None:
    sheets = pd.read_excel(path, sheet_name=None, keep_default_na=False)
    notes = sheets["Encounters_Notes"]
    if "Note_Text_Clean" in notes.columns:  # audits read the canonical text
        notes["Note_Text"] = notes["Note_Text_Clean"]
    re_admits = adm[adm.Admission_Kind == "Readmission"]
    re_keys = set(zip(re_admits.Patient_ID, re_admits.Admit_Date.astype(str)))
    is_re = [(pid, str(a)) in re_keys for pid, a in zip(notes.Patient_ID, notes.Admission_Date)]
    idx_notes = notes[[not x for x in is_re]]
    pts = sheets["Patients"].copy()
    counts = idx_notes.groupby("Patient_ID").agg(n_enc=("Encounter_ID", "nunique"), n_notes=("Note_ID", "count"))
    pts["Num_Encounters"] = pts.Patient_ID.map(counts.n_enc)
    pts["Num_Notes"] = pts.Patient_ID.map(counts.n_notes)
    sheets["Patients"], sheets["Encounters_Notes"] = pts, idx_notes
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)


def num(pattern: str, text: str, cast=float):
    m = re.search(pattern, text)
    return cast(m.group(1)) if m else None


def check_readmissions(path: Path) -> list[tuple[str, str]]:
    pts = pd.read_excel(path, "Patients", keep_default_na=False).set_index("Patient_ID")
    notes = pd.read_excel(path, "Encounters_Notes", keep_default_na=False)
    if "Note_Text_Clean" in notes.columns:
        notes["Note_Text"] = notes["Note_Text_Clean"]
    adm = pd.read_excel(path, "Admissions", keep_default_na=False)
    issues = []
    for pid, a in adm.groupby("Patient_ID"):
        p = pts.loc[pid]
        add = lambda msg: issues.append((pid, msg))  # noqa: E731
        a = a.sort_values("Admission_Number")
        idx = a.iloc[0]
        if idx.Admission_Kind != "Index" or idx.Admit_Date != p.Admit_Date:
            add("first admission is not the index stay")
        index_dc = date.fromisoformat(str(idx.Discharge_Date))
        re_rows = a[a.Admission_Kind == "Readmission"]
        if len(re_rows) != p.Num_Readmissions_1y:
            add("Num_Readmissions_1y differs from Admissions sheet")
        within30 = len(re_rows) and int(re_rows.iloc[0].Days_Since_Prior_Discharge) <= 30
        if ("Yes" if within30 else "No") != p.Readmitted_30d:
            add("Readmitted_30d flag differs")
        prev_dc, prev_meds = index_dc, str(idx.Discharge_Meds)
        pn = notes[notes.Patient_ID == pid]
        first_re = date.fromisoformat(str(re_rows.iloc[0].Admit_Date)) if len(re_rows) else None
        if first_re is not None:
            late = pn[(pn.Encounter_Type != "Inpatient") & (pd.to_datetime(pn.Encounter_Date).dt.date >= first_re)]
            if len(late):
                add(f"{len(late)} outpatient/telephone notes dated after the first readmission")
        for _, r in re_rows.iterrows():
            admit, dc = date.fromisoformat(str(r.Admit_Date)), date.fromisoformat(str(r.Discharge_Date))
            if admit <= prev_dc:
                add(f"readmission {r.Admission_Number} starts before the prior discharge")
            if (admit - prev_dc).days != int(r.Days_Since_Prior_Discharge):
                add(f"readmission {r.Admission_Number}: days since prior discharge wrong")
            if dc > index_dc + timedelta(days=365):
                add(f"readmission {r.Admission_Number} ends more than a year after the index discharge")
            if (dc - admit).days != int(r.LOS_days):
                add(f"readmission {r.Admission_Number}: LOS does not match dates")
            stay = pn[pn.Admission_Date.astype(str) == str(r.Admit_Date)]
            types = stay.Note_Type.value_counts()
            for t in ("ED Note", "H&P Note", "Discharge Summary"):
                if types.get(t, 0) != 1:
                    add(f"readmission {r.Admission_Number}: expected one {t}")
            if types.get("Progress Note", 0) != int(r.LOS_days) - 1:
                add(f"readmission {r.Admission_Number}: progress notes are not one per hospital day")
            d = pd.to_datetime(stay.Encounter_Date).dt.date
            if len(stay) and (d.min() < admit or d.max() > dc):
                add(f"readmission {r.Admission_Number}: note dated outside the stay")
            for _, nr in stay.iterrows():
                if str(p.MRN) not in nr.Note_Text or pid not in nr.Note_Text or nr.Encounter_ID not in nr.Note_Text:
                    add(f"readmission {r.Admission_Number}: {nr.Note_Type} missing identifiers")
            if stay.empty:
                continue
            hp = stay[stay.Note_Type == "H&P Note"].Note_Text.iloc[0]
            ds = stay[stay.Note_Type == "Discharge Summary"].Note_Text.iloc[0]
            if g.med_list(str(r.Home_Meds_at_Admit).split("; ")) not in hp:
                add(f"readmission {r.Admission_Number}: H&P home medications differ from Home_Meds_at_Admit")
            if g.med_list(str(r.Discharge_Meds).split("; ")) not in ds:
                add(f"readmission {r.Admission_Number}: discharge summary medications differ from Admissions sheet")
            age = g.age_at(date.fromisoformat(p.DOB), admit)
            age_dc = g.age_at(date.fromisoformat(p.DOB), dc)
            if g.egfr(float(r.Discharge_Creatinine), age_dc, p.Sex) != int(r.Discharge_eGFR):
                add(f"readmission {r.Admission_Number}: discharge eGFR does not match creatinine")
            if f"{age}-year-old" not in stay[stay.Note_Type == "ED Note"].Note_Text.iloc[0]:
                add(f"readmission {r.Admission_Number}: age in ED note differs")
            meds = str(r.Discharge_Meds).split("; ")
            gfr = int(r.Discharge_eGFR)
            for m in meds:
                if g.drug(m) == "metformin" and g.metformin_for(gfr) != m:
                    add(f"readmission {r.Admission_Number}: {m} wrong for eGFR {gfr}")
                if g.drug(m) == "empagliflozin" and gfr < 20:
                    add(f"readmission {r.Admission_Number}: empagliflozin with eGFR {gfr}")
                if g.drug(m) == "apixaban" and g.apixaban_for(age_dc, float(r.Discharge_Weight_kg),
                                                              float(r.Discharge_Creatinine)) != m:
                    add(f"readmission {r.Admission_Number}: apixaban dose criteria not met")
            if r.Reason_Group == "Hypoglycemia" and "glargine" not in prev_meds:
                add(f"readmission {r.Admission_Number}: hypoglycemia readmission without insulin")
            if r.Reason_Group == "COPD" and "COPD" not in p.Comorbidities:
                add(f"readmission {r.Admission_Number}: COPD exacerbation without COPD")
            if r.Reason_Group == "AF RVR" and "atrial fibrillation" not in p.Comorbidities:
                add(f"readmission {r.Admission_Number}: AF readmission without AF")
            prev_dc, prev_meds = dc, str(r.Discharge_Meds)
    return issues


def main():
    path = Path(sys.argv[1]).resolve()
    adm = pd.read_excel(path, "Admissions", keep_default_na=False)
    with tempfile.TemporaryDirectory() as tmp:
        view = Path(tmp) / f"index_only_{path.name}"
        index_view(path, view, adm)
        print("== Index stay (original v2 audit on index-only encounters)")
        res = subprocess.run([sys.executable, str(V2 / "audit_cohort_v2.py"), str(view)], capture_output=True, text=True,
                             cwd=V2)
        print(res.stdout.strip() or res.stderr.strip())
    print("== Readmissions")
    issues = check_readmissions(path)
    n_re = int((adm.Admission_Kind == "Readmission").sum())
    print(f"Checked {n_re} readmissions for {adm.Patient_ID.nunique()} patients")
    for pid, msg in issues:
        print(f"  {pid}: {msg}")
    print("No issues found." if not issues else f"{len(issues)} issues")


if __name__ == "__main__":
    main()
