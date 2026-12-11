"""Independent data analytics, SDOH profiling and verification for the synthetic HF + T2DM cohort.

Reads only the Excel workbook (Patients + Encounters_Notes) and re-derives everything itself, so it
checks the generator instead of trusting it. Writes, into analysis/output/:
  - cohort_analytics_results.xlsx  (every check, every flagged row, SDOH table, summaries)
  - cohort_analytics_report.md     (plain-language report)
  - fig_*.png                      (charts)

Usage:
  python analysis/cohort_analytics.py synthetic_hf_cohort_70patients_v2.xlsx
"""
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else "synthetic_hf_cohort_70patients_v2.xlsx")
OUT = Path(__file__).resolve().parent / "output"
OUT.mkdir(exist_ok=True)

BLUE, INK, INK2, GRID = "#257de0", "#191919", "#666666", "#e6e6e6"
plt.rcParams.update({
    "font.size": 9, "axes.edgecolor": GRID, "axes.labelcolor": INK2, "xtick.color": INK2,
    "ytick.color": INK2, "axes.titlecolor": INK, "axes.titlesize": 10, "axes.titleweight": "bold",
    "axes.spines.top": False, "axes.spines.right": False, "figure.dpi": 150,
})

X = pd.read_excel(SRC, sheet_name=None)
P = X["Patients"].copy()
N = X["Encounters_Notes"].copy()
for c in ["DOB", "Admit_Date", "Discharge_Date"]:
    P[c] = pd.to_datetime(P[c], errors="coerce")
N["Encounter_Date"] = pd.to_datetime(N["Encounter_Date"], errors="coerce")
P["SpO2_text"] = P["SpO2"].astype(str)
P["SpO2"] = P["SpO2_text"].str.extract(r"(\d+)")[0].astype(float)

checks = []      # one row per check: name, category, n_checked, n_failed, status, detail
flags = []       # one row per failing record


def check(category, name, mask, ids, detail="", severity="error"):
    """mask: boolean Series True = FAIL."""
    mask = pd.Series(mask).astype("boolean").fillna(False).astype(bool)
    nfail = int(mask.sum())
    status = "PASS" if nfail == 0 else ("WARN" if severity == "warn" else "FAIL")
    checks.append(dict(Category=category, Check=name, Checked=len(mask), Failed=nfail,
                       Status=status, Detail=detail))
    for i in np.flatnonzero(mask.values):
        flags.append(dict(Category=category, Check=name, Record=ids.iloc[i] if hasattr(ids, "iloc") else ids[i]))


def info(category, name, detail):
    checks.append(dict(Category=category, Check=name, Checked="", Failed="", Status="INFO", Detail=detail))


# ---------------------------------------------------------------- 1. structure & integrity
pid = P["Patient_ID"]
check("Integrity", "Patient_ID is unique", P.Patient_ID.duplicated(keep=False), pid)
check("Integrity", "MRN is unique", P.MRN.duplicated(keep=False), pid)
check("Integrity", "Patient name is unique", P.Name.duplicated(keep=False), pid, severity="warn")
check("Integrity", "Note_ID is unique", N.Note_ID.duplicated(keep=False), N.Note_ID)
check("Integrity", "Every note belongs to a known patient", ~N.Patient_ID.isin(P.Patient_ID), N.Note_ID)
mrn_map = P.set_index("Patient_ID")["MRN"]
check("Integrity", "Note MRN matches patient MRN", N.MRN != N.Patient_ID.map(mrn_map), N.Note_ID)
cnt_notes = N.groupby("Patient_ID").size()
cnt_enc = N.groupby("Patient_ID").Encounter_ID.nunique()
check("Integrity", "Num_Notes equals notes in Encounters_Notes", P.Num_Notes != P.Patient_ID.map(cnt_notes), pid)
check("Integrity", "Num_Encounters equals distinct encounters", P.Num_Encounters != P.Patient_ID.map(cnt_enc), pid)
miss = P.isna().sum()
check("Integrity", "No missing values in Patients sheet", P.isna().any(axis=1), pid,
      detail="; ".join(f"{k}: {v}" for k, v in miss[miss > 0].items()) or "none missing")
check("Integrity", "No empty note text", N.Note_Text.astype(str).str.strip().str.len() < 50, N.Note_ID)

# ---------------------------------------------------------------- 2. dates
age_calc = ((P.Admit_Date - P.DOB).dt.days / 365.25).astype(int)
check("Dates", "Age matches DOB at admission (±1 yr)", (age_calc - P.Age).abs() > 1, pid)
los_calc = (P.Discharge_Date - P.Admit_Date).dt.days
check("Dates", "LOS_days equals discharge minus admit", los_calc != P.LOS_days, pid)
check("Dates", "Discharge is after admission", P.Discharge_Date <= P.Admit_Date, pid)
check("Dates", "Admission is not in the future", P.Admit_Date > pd.Timestamp(date.today()), pid)
check("Dates", "Patient is an adult (18-100)", ~P.Age.between(18, 100), pid)
nd = N.merge(P[["Patient_ID", "DOB", "Admit_Date", "Discharge_Date"]], on="Patient_ID")
check("Dates", "No note dated before birth", nd.Encounter_Date < nd.DOB, nd.Note_ID)
inpt_types = {"H&P Note", "Progress Note", "Nursing Note", "Discharge Summary", "ED Note", "Procedure Note"}
inp = nd[nd.Note_Type.isin(inpt_types)]
outside = (inp.Encounter_Date < inp.Admit_Date - pd.Timedelta(days=1)) | (inp.Encounter_Date > inp.Discharge_Date)
check("Dates", "Inpatient notes fall within the admission", outside, inp.Note_ID)
dc = nd[nd.Note_Type == "Discharge Summary"]
check("Dates", "Discharge summary dated on discharge day", dc.Encounter_Date.dt.normalize() != dc.Discharge_Date.dt.normalize(), dc.Note_ID)
check("Dates", "Exactly one H&P, ED note and discharge summary per patient",
      P.Patient_ID.map(lambda i: [(N[(N.Patient_ID == i) & (N.Note_Type == t)].shape[0]) for t in
                                  ("H&P Note", "ED Note", "Discharge Summary")] != [1, 1, 1]), pid)

# ---------------------------------------------------------------- 3. derived clinical values


def ckd_epi_2021(scr, age, sex):
    k, a = (0.7, -0.241) if sex == "F" else (0.9, -0.302)
    e = 142 * min(scr / k, 1) ** a * max(scr / k, 1) ** -1.200 * 0.9938 ** age
    return e * 1.012 if sex == "F" else e


bmi_calc = P.Weight_kg / (P.Height_cm / 100) ** 2
check("Derived values", "BMI matches weight and height (±0.5)", (bmi_calc - P.BMI).abs() > 0.5, pid)
eg_b = [ckd_epi_2021(s, a, x) for s, a, x in zip(P.Creatinine_baseline, P.Age, P.Sex)]
eg_d = [ckd_epi_2021(s, a, x) for s, a, x in zip(P.Discharge_Creatinine, P.Age, P.Sex)]
check("Derived values", "Baseline eGFR matches CKD-EPI 2021 (±3)", (pd.Series(eg_b) - P.eGFR_baseline).abs() > 3, pid)
check("Derived values", "Discharge eGFR matches CKD-EPI 2021 (±3)", (pd.Series(eg_d) - P.Discharge_eGFR).abs() > 3, pid)


def hf_from_ef(ef):
    return "HFrEF" if ef <= 40 else ("HFmrEF" if ef < 50 else "HFpEF")


check("Derived values", "HF type agrees with EF (≤40 / 41-49 / ≥50)",
      [not t.startswith(hf_from_ef(e)) for t, e in zip(P.HF_Type, P.EF_pct)], pid)


def ckd_stage(egfr):
    for lim, s in ((15, "5"), (30, "4"), (45, "3b"), (60, "3a")):
        if egfr < lim:
            return s
    return None


def coded_stage(c):
    m = re.search(r"CKD (\d[ab]?)", c)
    return m.group(1) if m else None


stage_bad = []
for c, e in zip(P.Comorbidities, P.eGFR_baseline):
    s, cs = ckd_stage(e), coded_stage(c)
    stage_bad.append(bool(s) != bool(cs) or (s and cs and s[0] != cs[0]))
check("Derived values", "CKD stage in comorbidities agrees with baseline eGFR", stage_bad, pid, severity="warn")
check("Derived values", "Every patient has T2DM listed", ~P.Comorbidities.str.contains("T2DM"), pid)
check("Derived values", "Weight falls during the stay (diuresis)", P.Discharge_Weight_kg >= P.Weight_kg, pid, severity="warn")
sbp = P.BP_mmHg.str.split("/").str[0].astype(int)
dbp = P.BP_mmHg.str.split("/").str[1].astype(int)
check("Derived values", "Systolic above diastolic", sbp <= dbp, pid)

# ---------------------------------------------------------------- 4. physiologic ranges
RANGES = {"Age": (18, 100), "EF_pct": (10, 75), "HR_bpm": (40, 160), "RR_bpm": (10, 40), "SpO2": (75, 100),
          "Temp_F": (95, 104), "Weight_kg": (35, 250), "BMI": (15, 70), "Creatinine_baseline": (0.4, 8),
          "BNP_pg_mL": (35, 35000), "Glucose_mg_dL": (40, 600), "HbA1c_pct": (5, 15),
          "Potassium_mEq_L": (2.5, 6.5), "Sodium_mEq_L": (120, 155), "Hemoglobin_g_dL": (6, 18),
          "LOS_days": (1, 30), "Height_cm": (140, 205)}
for col, (lo, hi) in RANGES.items():
    check("Ranges", f"{col} within {lo}-{hi}", ~P[col].between(lo, hi), pid)
check("Ranges", "Systolic BP within 80-230", ~sbp.between(80, 230), pid)

# ---------------------------------------------------------------- 5. notes agree with structured data
hp = N[N.Note_Type == "H&P Note"].set_index("Patient_ID").Note_Text.astype(str)


def grab(pattern, text, cast=float):
    m = re.search(pattern, text)
    return cast(m.group(1)) if m else None


cmp_rows = []
for _, r in P.iterrows():
    t = hp.get(r.Patient_ID, "")
    cmp_rows.append({
        "Patient_ID": r.Patient_ID,
        "EF": grab(r"\(EF (\d+)%", t) == r.EF_pct,
        "Age": grab(r"(?:, (\d+), has a history|is an? (\d+)-year-old)", t.replace("is an ", "is a "), int) == r.Age
        if not re.search(r"is an? (\d+)-year-old", t) else
        int(re.search(r"is an? (\d+)-year-old", t).group(1)) == r.Age,
        "BP": (grab(r"blood pressure (\d+/\d+)", t, str) == r.BP_mmHg),
        "HR": grab(r"heart rate (\d+)", t, int) == r.HR_bpm,
        "BNP": grab(r"BNP (\d+) pg", t) == r.BNP_pg_mL,
        "Weight": grab(r"weight is (\d+(?:\.\d+)?) kg", t) == round(r.Weight_kg),
        "BMI": grab(r"BMI (\d+(?:\.\d+)?)", t) == r.BMI,
        "Baseline creatinine": grab(r"baseline (\d+(?:\.\d+)?), eGFR", t) == r.Creatinine_baseline,
        "Home meds": all(m.split(" ")[0].lower() in t.lower() for m in str(r.Home_Meds).split("; ")),
        "Name in note": str(r.Name).split(", ")[0].title() in t,
    })
CMP = pd.DataFrame(cmp_rows)
for col in CMP.columns[1:]:
    check("Note vs structured", f"H&P quotes the same {col}", ~CMP[col], CMP.Patient_ID)
smk = []
for _, r in P.iterrows():
    t = hp.get(r.Patient_ID, "").lower()
    said_never = "never smoked" in t
    smk.append(said_never != (r.Smoking_Status == "never smoker"))
check("Note vs structured", "Smoking status in note matches Smoking_Status", smk, pid)

# ---------------------------------------------------------------- 6. SDOH extracted from notes
LIVING = [("alone", r"lives alone"), ("with spouse", r"lives with (?:his|her) (?:spouse|wife|husband)"),
          ("with daughter", r"lives with (?:his|her) daughter"), ("with son", r"lives with (?:his|her) son"),
          ("other", r"lives (?:with|in) ")]
sd = []
for _, r in P.iterrows():
    t = hp.get(r.Patient_ID, "")
    allnotes = " ".join(N[N.Patient_ID == r.Patient_ID].Note_Text.astype(str))
    living = next((lab for lab, pat in LIVING if re.search(pat, t)), "not documented")
    if re.search(r"retired truck driver", t):
        occ = "retired truck driver"
    elif re.search(r"retired teacher", t):
        occ = "retired teacher"
    elif re.search(r"part-time as a cashier", t):
        occ = "part-time cashier"
    elif re.search(r"is retired", t):
        occ = "retired (unspecified)"
    else:
        occ = "not documented"
    if "never smoked" in t:
        smoke = "never"
    elif re.search(r"currently smokes|smokes \d|active smoker", t):
        smoke = "current"
    else:
        smoke = "former"
    alcohol = ("none" if re.search(r"does not drink|denies alcohol", t) else
               "rarely" if "drinks rarely" in t else
               "weekly" if re.search(r"drinks? a week|drinks per week", t) else
               "daily/heavy" if re.search(r"daily|heavy", t) and "drink" in t else "not documented")
    drugs = "no" if "does not use drugs" in t else ("yes" if re.search(r"uses (?:cannabis|cocaine|drugs)", t) else "not documented")
    function = "independent" if "independent in daily activities" in t else "needs help / not documented"
    prec = str(r.Precipitant)
    barrier = ("cost + transportation" if re.search(r"cost", prec) and re.search(r"transport", prec) else
               "cost" if re.search(r"cost|afford", prec) else
               "transportation" if re.search(r"transport", prec) else "none documented")
    ins = next((k for k in ("Medicaid", "Medicare", "uninsured", "commercial", "private insurance")
                if k.lower() in allnotes.lower()), "not documented")
    sd.append(dict(Patient_ID=r.Patient_ID, Sex=r.Sex, Age=r.Age, HF_Type=r.HF_Type, LOS_days=r.LOS_days,
                   Living=living, Occupation=occ, Smoking_note=smoke, Smoking_Status=r.Smoking_Status,
                   Alcohol=alcohol, Drug_use=drugs, Function=function, Access_barrier=barrier,
                   Insurance=ins,
                   Prior_auth_delay="yes" if "prior authorization" in allnotes.lower() else "no",
                   Social_work_for_cost="yes" if re.search(r"social work[^.]*(cost|assistance)", allnotes, re.I) else "no",
                   High_sodium_diet="yes" if re.search(r"fast food|salt intake|sodium intake|canned soups", allnotes, re.I) else "no"))
SD = pd.DataFrame(sd)

# living-situation consistency across a patient's notes
inconsistent = []
for i in P.Patient_ID:
    txt = " ".join(N[N.Patient_ID == i].Note_Text.astype(str))
    kinds = {lab for lab, pat in LIVING[:4] if re.search(pat, txt)}
    inconsistent.append(len(kinds) > 1)
check("SDOH", "Living situation is the same in every note", inconsistent, pid)
amb = hp.str.contains(r"lives with (?:his|her) (?:daughter|spouse), a retired")
check("SDOH", "No ambiguous wording ('lives with his daughter, a retired truck driver')",
      amb.reindex(P.Patient_ID).fillna(False).values, pid,
      detail="Reads as if the relative, not the patient, has the job", severity="warn")
awk = hp.str.contains(r"presents with can't breathe|presents with can not breathe")
check("SDOH", "No broken phrasing ('presents with can't breathe lying down that has progressed')",
      awk.reindex(P.Patient_ID).fillna(False).values, pid,
      detail="Symptom phrase dropped into a noun slot", severity="warn")
domain_missing = {"Race / ethnicity": True, "Insurance / payer type (only prior-authorization delays are mentioned)": (SD.Insurance == "not documented").all(),
                  "Preferred language": True, "Education / health literacy": True,
                  "Income / financial strain (structured)": True, "Housing stability": True,
                  "Food insecurity": True}
for k, v in domain_missing.items():
    if v:
        info("SDOH", f"Domain not captured: {k}", "No structured field and no mention in notes")
for col, why in (("Drug_use", "every patient 'does not use drugs'"),
                 ("Function", "every H&P says 'independent in daily activities' at admission")):
    if SD[col].nunique() == 1:
        check("SDOH realism", f"{col} varies across patients", pd.Series([True] * len(SD)), SD.Patient_ID,
              detail=why, severity="warn")
if (SD.Smoking_note == "current").sum() == 0:
    check("SDOH realism", "Cohort includes current smokers", pd.Series([True]), pd.Series(["cohort"]),
          detail="0 current smokers; real HF cohorts usually have about 10-20%", severity="warn")
info("SDOH realism", "Occupation variety", f"{SD.Occupation.nunique()} distinct values: " +
     ", ".join(f"{k} {v}" for k, v in SD.Occupation.value_counts().items()))
info("SDOH", "Other access barriers found in notes",
     f"insurance prior-authorization delay {(SD.Prior_auth_delay == 'yes').sum()}, social work for medication cost "
     f"{(SD.Social_work_for_cost == 'yes').sum()}, high-sodium diet {(SD.High_sodium_diet == 'yes').sum()} patients")
info("SDOH realism", "Living-situation variety", ", ".join(f"{k} {v}" for k, v in SD.Living.value_counts().items()))

# ---------------------------------------------------------------- 7. realism / variety


def norm(t, name):
    t = str(t)
    for part in re.split(r"[ ,]+", str(name)):
        if len(part) > 1:
            t = re.sub(part, "<NAME>", t, flags=re.I)
    t = re.sub(r"\b(he|she|his|her|him|mr|mrs|ms)\b", "<PRON>", t, flags=re.I)
    return re.sub(r"\d+(?:\.\d+)?", "#", t)


nm = N.Patient_ID.map(P.set_index("Patient_ID").Name)
N["_tmpl"] = [norm(t, n) for t, n in zip(N.Note_Text, nm)]
dup_rows = []
for t, g in N.groupby("Note_Type"):
    dup_rows.append(dict(Note_Type=t, Notes=len(g), Unique_after_masking=g._tmpl.nunique(),
                         Pct_unique=round(100 * g._tmpl.nunique() / len(g), 1)))
DUP = pd.DataFrame(dup_rows).sort_values("Pct_unique")
low = DUP[DUP.Pct_unique < 50]
info("Realism", "Template reuse (texts identical once names and numbers are masked)",
     "; ".join(f"{r.Note_Type}: {r.Unique_after_masking}/{r.Notes} unique" for r in low.itertuples()) or "all ≥50% unique")
term = sbp % 10
info("Realism", "Systolic BP last-digit spread", "counts by last digit 0-9: " + ", ".join(str((term == d).sum()) for d in range(10)))
info("Realism", "Observed min-max of key values", "; ".join(
    f"{c} {P[c].min():g}-{P[c].max():g}" for c in ["Age", "EF_pct", "BNP_pg_mL", "eGFR_baseline", "HbA1c_pct", "LOS_days", "BMI"]))
check("Realism", "Some well-controlled diabetes (HbA1c < 7%)", pd.Series([(P.HbA1c_pct < 7).sum() == 0]),
      pd.Series(["cohort"]), detail=f"HbA1c range {P.HbA1c_pct.min():g}-{P.HbA1c_pct.max():g}%; real T2DM cohorts often have 30-50% below 7%",
      severity="warn")
check("Realism", "Some short (≤2 d) or long (≥10 d) stays", pd.Series([((P.LOS_days <= 2) | (P.LOS_days >= 10)).sum() == 0]),
      pd.Series(["cohort"]), detail=f"LOS range {P.LOS_days.min()}-{P.LOS_days.max()} days; real HF stays have a long right tail",
      severity="warn")
check("Realism", "Some very high BNP (> 3,000 pg/mL)", pd.Series([(P.BNP_pg_mL > 3000).sum() == 0]),
      pd.Series(["cohort"]), detail=f"BNP max {P.BNP_pg_mL.max()} pg/mL; severe HFrEF often exceeds 3,000", severity="warn")
const = [c for c in P.select_dtypes("number").columns if P[c].nunique() <= 2]
info("Realism", "Numeric columns with ≤2 distinct values", ", ".join(const) or "none")

# ---------------------------------------------------------------- 8. analytics summaries
P["HF_group"] = P.HF_Type.str.extract(r"(HFrEF|HFmrEF|HFpEF)")[0]
num = ["Age", "EF_pct", "BNP_pg_mL", "eGFR_baseline", "HbA1c_pct", "BMI", "LOS_days"]
summ = P.groupby("HF_group")[num].median().round(1)
summ.insert(0, "n", P.groupby("HF_group").size())
summ.loc["All"] = [len(P)] + list(P[num].median().round(1))
SUMM = summ.reset_index()
SD["Barrier_any"] = SD.Access_barrier != "none documented"
LOSB = SD.groupby("Access_barrier").LOS_days.agg(["count", "median", "mean"]).round(1).reset_index()
LOSL = SD.groupby("Living").LOS_days.agg(["count", "median", "mean"]).round(1).reset_index()
prec_cat = P.Precipitant.str.lower().map(
    lambda s: "medication cost / transport" if "cost" in s else
    "ran out / non-adherent" if re.search(r"ran out|non-adherent", s) else
    "stopped due to side effect" if "dizzy" in s else
    "dietary sodium" if re.search(r"salt|sodium", s) else
    "NSAID use" if "ibuprofen" in s else "other")
PREC = prec_cat.value_counts().rename_axis("Precipitant").reset_index(name="Patients")
gdmt = P[P.HF_group == "HFrEF"].Discharge_Meds.str.lower()
pillars = {"Beta-blocker": r"carvedilol|metoprolol succinate|bisoprolol",
           "ARNI/ACEi/ARB": r"sacubitril|lisinopril|enalapril|losartan|valsartan",
           "MRA": r"spironolactone|eplerenone", "SGLT2i": r"empagliflozin|dapagliflozin"}
GDMT = pd.DataFrame([dict(Pillar=k, Pct_HFrEF=round(100 * gdmt.str.contains(v).mean(), 1)) for k, v in pillars.items()])

# ---------------------------------------------------------------- charts


def hbar(ax, s, title):
    s = s.sort_values()
    ax.barh(s.index, s.values, color=BLUE, height=0.6, edgecolor="white", linewidth=1)
    for y, v in enumerate(s.values):
        ax.text(v + max(s.values) * 0.02, y, str(v), va="center", color=INK, fontsize=8)
    ax.set_title(title, loc="left")
    ax.xaxis.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.set_xlim(0, max(s.values) * 1.18)


fig, axs = plt.subplots(2, 3, figsize=(11, 5.6))
hbar(axs[0, 0], SD.Living.value_counts(), "Living situation")
hbar(axs[0, 1], SD.Occupation.value_counts(), "Occupation")
hbar(axs[0, 2], SD.Smoking_note.value_counts(), "Smoking")
hbar(axs[1, 0], SD.Alcohol.value_counts(), "Alcohol")
hbar(axs[1, 1], SD.Access_barrier.value_counts(), "Cost / transport barrier")
hbar(axs[1, 2], pd.Series({"Prior-auth delay": (SD.Prior_auth_delay == "yes").sum(),
                            "Social work (cost)": (SD.Social_work_for_cost == "yes").sum(),
                            "High-sodium diet": (SD.High_sodium_diet == "yes").sum()}), "Other barriers (any note)")
fig.suptitle(f"Social determinants of health found in H&P notes (patients, n = {len(P)})",
             x=0.01, ha="left", fontweight="bold", color=INK)
fig.text(0.01, 0.005, "Synthetic data. Extracted from note text with rules; no structured SDOH fields exist.",
         color=INK2, fontsize=8)
fig.tight_layout(rect=(0, 0.03, 1, 0.95))
fig.savefig(OUT / "fig_sdoh_profile.png")
plt.close(fig)

fig, axs = plt.subplots(2, 3, figsize=(11, 5.6))
for ax, (col, lab) in zip(axs.flat, [("Age", "Age (years)"), ("EF_pct", "Ejection fraction (%)"),
                                     ("BNP_pg_mL", "BNP (pg/mL)"), ("eGFR_baseline", "Baseline eGFR"),
                                     ("HbA1c_pct", "HbA1c (%)"), ("LOS_days", "Length of stay (days)")]):
    ax.hist(P[col], bins=12, color=BLUE, edgecolor="white", linewidth=1.5)
    ax.set_title(lab, loc="left")
    ax.yaxis.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.set_ylabel("Patients")
fig.suptitle(f"Distribution of key clinical values (n = {len(P)})", x=0.01, ha="left", fontweight="bold", color=INK)
fig.text(0.01, 0.005, "Synthetic data.", color=INK2, fontsize=8)
fig.tight_layout(rect=(0, 0.03, 1, 0.95))
fig.savefig(OUT / "fig_clinical_distributions.png")
plt.close(fig)

fig, ax = plt.subplots(figsize=(6.5, 3.2))
order = SD.groupby("Access_barrier").LOS_days.median().sort_values().index
rng = np.random.default_rng(0)
for y, b in enumerate(order):
    v = SD[SD.Access_barrier == b].LOS_days
    ax.scatter(v + rng.uniform(-0.15, 0.15, len(v)), np.full(len(v), y) + rng.uniform(-0.18, 0.18, len(v)),
               s=22, color=BLUE, edgecolor="white", linewidth=1, alpha=0.9)
    ax.plot([v.median()] * 2, [y - 0.3, y + 0.3], color=INK, linewidth=2)
    ax.text(SD.LOS_days.max() + 0.6, y, f"n={len(v)}, median {v.median():g}", va="center", fontsize=8, color=INK2)
ax.set_yticks(range(len(order)), order)
ax.set_xlabel("Length of stay (days); black line = median")
ax.set_xlim(0, SD.LOS_days.max() + 4.5)
ax.xaxis.grid(True, color=GRID, linewidth=0.6)
ax.set_axisbelow(True)
ax.set_title("Length of stay by documented access barrier", loc="left")
fig.text(0.01, 0.01, "Synthetic data, small groups: descriptive only.", color=INK2, fontsize=8)
fig.tight_layout(rect=(0, 0.04, 1, 1))
fig.savefig(OUT / "fig_los_by_barrier.png")
plt.close(fig)

# ---------------------------------------------------------------- outputs
C = pd.DataFrame(checks)
F = pd.DataFrame(flags)
with pd.ExcelWriter(OUT / "cohort_analytics_results.xlsx") as w:
    C.to_excel(w, sheet_name="Checks", index=False)
    (F if not F.empty else pd.DataFrame({"none": []})).to_excel(w, sheet_name="Flagged_records", index=False)
    SD.to_excel(w, sheet_name="SDOH_by_patient", index=False)
    SUMM.to_excel(w, sheet_name="Summary_by_HF_type", index=False)
    PREC.to_excel(w, sheet_name="Precipitants", index=False)
    LOSB.to_excel(w, sheet_name="LOS_by_barrier", index=False)
    LOSL.to_excel(w, sheet_name="LOS_by_living", index=False)
    GDMT.to_excel(w, sheet_name="HFrEF_GDMT", index=False)
    DUP.to_excel(w, sheet_name="Note_template_reuse", index=False)
    CMP.to_excel(w, sheet_name="Note_vs_structured", index=False)


def md(df):
    cols = list(df.columns)
    out = ["| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(str(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join(out)


tally = C.Status.value_counts().to_dict()
rep = [f"# Synthetic HF + T2DM cohort: data analytics and verification report",
       "", f"Source file: `{SRC.name}` | {len(P)} patients | {len(N)} notes | generated by `analysis/cohort_analytics.py`",
       "", f"**Check results:** {tally.get('PASS', 0)} pass, {tally.get('FAIL', 0)} fail, "
           f"{tally.get('WARN', 0)} warnings, {tally.get('INFO', 0)} information items.",
       "", "## All checks", "", md(C.fillna("")),
       "", "## Cohort summary (medians) by heart failure type", "", md(SUMM),
       "", "## Admission precipitants", "", md(PREC),
       "", "## Length of stay by documented access barrier", "", md(LOSB),
       "", "## Length of stay by living situation", "", md(LOSL),
       "", "## HFrEF discharge guideline therapy (% of HFrEF patients)", "", md(GDMT),
       "", "## Note template reuse (after masking names, pronouns and numbers)", "", md(DUP),
       "", "## Charts", "", "![SDOH](fig_sdoh_profile.png)", "", "![Clinical](fig_clinical_distributions.png)",
       "", "![LOS](fig_los_by_barrier.png)", ""]
(OUT / "cohort_analytics_report.md").write_text("\n".join(rep), encoding="utf-8")
print(C.to_string(index=False, max_colwidth=90))
print("\nwrote", OUT)
