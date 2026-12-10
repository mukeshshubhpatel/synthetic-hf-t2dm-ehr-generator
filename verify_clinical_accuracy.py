"""
Clinical-accuracy verification toolkit for the synthetic HF + T2DM cohort workbook.

Written independently of the generator (EHR_synth_dec_1_v2.py) and of audit_cohort_v2.py:
it imports neither, and every rule below is re-derived from the cited guideline or drug label,
so a mistake shared by the generator and its own checks can still be caught here.

Three commands:

  1) Automated checks -> Excel report
       python verify_clinical_accuracy.py check synthetic_hf_cohort_70patients_v2.xlsx
       python verify_clinical_accuracy.py check FILE.xlsx --llm qwen2.5:7b --llm-notes 40   (optional local-LLM triage)

     Layers:
       A. Guideline / label rules      (2022 AHA/ACC/HFSA HF, ADA Standards of Care, KDIGO, 2023 ACC/AHA AF, FDA labels)
       B. Dose checks                  (max single / daily dose, renal dose limits; structured lists AND every dose in note text)
       C. Structured data integrity    (physiologic ranges, eGFR recomputation, staging, dates, weights)
       D. Note cross-checks            (identifiers, EF, sex/pronouns, allergies vs meds, note dates)
       E. Realism vs published cohorts (ADHERE, GWTG-HF, CHAMP-HF, DOSE: approximate bands)
       F. Variety                      (near-constant measurements, boilerplate sentences)
       G. Optional local LLM triage    (flags only; never a verdict)

  2) Blinded clinician-review workbooks (stratified sample, dropdown rubric, one file per reviewer)
       python verify_clinical_accuracy.py review FILE.xlsx --n 60 --seed 1

  3) Score the completed reviews (Cohen's kappa, error rate with exact 95% CI, adjudication list)
       python verify_clinical_accuracy.py score clinician_review_A.xlsx clinician_review_B.xlsx

Severity used in findings:
  MAJOR   contraindicated / unsafe / internally impossible
  GAP     guideline-recommended therapy or work-up missing with no documented reason
  MINOR   deviation from a recommendation that a clinician may reasonably accept
  REVIEW  needs clinical judgement
  REALISM clinically acceptable but unlike real-world data

No patient data leaves the machine (the optional LLM runs on local Ollama only).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import urllib.request
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

# ---------------------------------------------------------------------------
# Reference knowledge 
# ---------------------------------------------------------------------------

SRC_HF = "2022 AHA/ACC/HFSA Heart Failure Guideline"
SRC_ADA = "ADA Standards of Care in Diabetes"
SRC_KDIGO = "KDIGO CKD / Diabetes in CKD guideline"
SRC_AF = "2023 ACC/AHA/ACCP/HRS Atrial Fibrillation Guideline"
SRC_LABEL = "FDA prescribing information"
SRC_WHO = "WHO anemia definition"

# name -> (max single dose, max daily dose, unit, source). Daily max None = not checked.
DOSE_LIMITS = {
    "furosemide": (600, 600, "mg", SRC_LABEL), "torsemide": (200, 200, "mg", SRC_LABEL),
    "bumetanide": (10, 10, "mg", SRC_LABEL), "carvedilol": (50, 100, "mg", SRC_LABEL),
    "metoprolol succinate": (200, 200, "mg", SRC_LABEL), "bisoprolol": (10, 10, "mg", SRC_HF),
    "lisinopril": (40, 40, "mg", SRC_HF + " (HF target dose)"), "enalapril": (20, 40, "mg", SRC_HF),
    "losartan": (150, 150, "mg", SRC_HF), "valsartan": (160, 320, "mg", SRC_HF),
    "sacubitril-valsartan": (97, 194, "mg", SRC_LABEL + " (sacubitril component)"),
    "spironolactone": (50, 50, "mg", SRC_HF), "eplerenone": (50, 50, "mg", SRC_HF),
    "empagliflozin": (25, 25, "mg", SRC_LABEL), "dapagliflozin": (10, 10, "mg", SRC_LABEL),
    "metformin": (1000, 2550, "mg", SRC_LABEL), "linagliptin": (5, 5, "mg", SRC_LABEL),
    "sitagliptin": (100, 100, "mg", SRC_LABEL), "atorvastatin": (80, 80, "mg", SRC_LABEL),
    "rosuvastatin": (40, 40, "mg", SRC_LABEL), "aspirin": (325, 325, "mg", "ACC/AHA (antiplatelet use)"),
    "apixaban": (10, 20, "mg", SRC_LABEL), "amlodipine": (10, 10, "mg", SRC_LABEL),
    "allopurinol": (800, 800, "mg", SRC_LABEL), "ferrous sulfate": (325, 975, "mg", SRC_LABEL),
    "potassium chloride": (40, 100, "mEq", SRC_LABEL), "tiotropium": (18, 18, "mcg", SRC_LABEL),
    "semaglutide": (2, None, "mg", SRC_LABEL + " (weekly SC)"),
}
IV_LOOP_SINGLE_REVIEW = {"furosemide": 200}  # single IV doses above this deserve a look

BETA_BLOCKERS_EB = ("carvedilol", "metoprolol succinate", "bisoprolol")  # evidence-based for HFrEF
ACEI = ("lisinopril", "enalapril", "ramipril", "captopril")
ARB = ("losartan", "valsartan", "candesartan")
ARNI = ("sacubitril-valsartan",)
MRA = ("spironolactone", "eplerenone")
SGLT2 = ("empagliflozin", "dapagliflozin")
DPP4 = ("linagliptin", "sitagliptin", "saxagliptin", "alogliptin")
GLP1 = ("semaglutide", "liraglutide", "dulaglutide", "tirzepatide")
OAC = ("apixaban", "rivaroxaban", "dabigatran", "edoxaban", "warfarin")
STATINS = ("atorvastatin", "rosuvastatin", "simvastatin", "pravastatin")
HARMFUL_IN_HF = {  # drug -> (severity, why, source)
    "pioglitazone": ("MAJOR", "thiazolidinedione causes fluid retention (boxed warning in HF)", SRC_HF),
    "rosiglitazone": ("MAJOR", "thiazolidinedione causes fluid retention (boxed warning in HF)", SRC_HF),
    "ibuprofen": ("MAJOR", "NSAIDs worsen HF and renal function", SRC_HF),
    "naproxen": ("MAJOR", "NSAIDs worsen HF and renal function", SRC_HF),
    "diclofenac": ("MAJOR", "NSAIDs worsen HF and renal function", SRC_HF),
    "celecoxib": ("MAJOR", "NSAIDs worsen HF and renal function", SRC_HF),
    "cilostazol": ("MAJOR", "contraindicated in heart failure", SRC_LABEL),
    "saxagliptin": ("MINOR", "DPP-4 inhibitor associated with HF hospitalisation", SRC_HF),
    "alogliptin": ("MINOR", "DPP-4 inhibitor associated with HF hospitalisation", SRC_HF),
    "dronedarone": ("MAJOR", "harmful in recently decompensated HFrEF", SRC_HF),
}
NON_DHP_CCB = ("diltiazem", "verapamil")
ASCVD = ("CAD", "prior MI", "PAD", "prior stroke")
ALLERGY_CLASSES = {
    "penicillin": ("amoxicillin", "ampicillin", "penicillin", "piperacillin", "nafcillin", "dicloxacillin"),
    "sulfa antibiotics": ("sulfamethoxazole", "trimethoprim-sulfamethoxazole", "sulfadiazine"),
    "codeine": ("codeine",),
}

# Physiologic plausibility (column -> (low, high)).
RANGES = {
    "Age": (18, 110), "EF_pct": (5, 80), "HR_bpm": (30, 200), "RR_bpm": (6, 50), "Temp_F": (94, 105),
    "Weight_kg": (30, 250), "BMI": (14, 70), "Creatinine_baseline": (0.3, 10), "Creatinine_peak": (0.3, 12),
    "BNP_pg_mL": (35, 35000), "Glucose_mg_dL": (40, 900), "HbA1c_pct": (4, 18), "Potassium_mEq_L": (2.5, 7.5),
    "Sodium_mEq_L": (115, 160), "Hemoglobin_g_dL": (5, 20), "LOS_days": (1, 60), "Height_cm": (130, 215),
    "Discharge_Potassium": (2.5, 6.5), "Discharge_Creatinine": (0.3, 10),
}

# Approximate real-world bands for HF hospitalisation cohorts. These are deliberately wide; confirm
# against the original publications before quoting them. A value outside the band is a REALISM flag,
# not a clinical error (this cohort is all-T2DM, which shifts some values).
BENCHMARKS = [
    ("Mean age (years)", lambda P: P.Age.mean(), 65, 80, "ADHERE / GWTG-HF: mean or median age ~72-75"),
    ("Female (%)", lambda P: 100 * (P.Sex == "F").mean(), 40, 55, "ADHERE ~52%, GWTG-HF ~45-50%"),
    ("Median length of stay (days)", lambda P: P.LOS_days.median(), 3, 6, "ADHERE median ~4.3; GWTG-HF ~4"),
    ("Median admission BNP (pg/mL)", lambda P: P.BNP_pg_mL.median(), 500, 1500, "ADHERE median ~840"),
    ("HFpEF, EF >= 50 (%)", lambda P: 100 * (P.EF_pct >= 50).mean(), 35, 55, "GWTG-HF ~46% HFpEF"),
    ("Atrial fibrillation (%)", lambda P: 100 * P.Comorbidities.str.contains("atrial fibrillation").mean(), 25, 45,
     "ADHERE ~31%; GWTG-HF ~35-40%"),
    ("eGFR < 60 at baseline (%)", lambda P: 100 * (P.eGFR_baseline < 60).mean(), 40, 70, "HF registries ~50-65%"),
    ("Mean admission systolic BP (mmHg)", lambda P: P.BP_mmHg.str.split("/").str[0].astype(int).mean(), 130, 150,
     "ADHERE mean ~144"),
    ("Median in-hospital weight loss (kg)", lambda P: (P.Weight_kg - P.Discharge_Weight_kg).median(), 1.5, 5,
     "DOSE / ADHERE: typically ~2-4 kg"),
    ("HFrEF discharged on BB + RAASi + MRA + SGLT2i (%)", lambda P: quad_rate(P), 0, 30,
     "CHAMP-HF / GWTG-HF: quadruple therapy at discharge well under 30%"),
]

# Measurements whose variety is checked across notes (label -> regex with one numeric group).
MEASUREMENTS = {
    "LAVI": r"LAVI (\d+)", "RVSP": r"RVSP of (\d+)", "E/e'": r"E/e' (\d+)", "LVIDd": r"LVIDd (\d+\.\d)",
    "IVC diameter": r"IVC is dilated at (\d\.\d)", "Braden": r"Braden score of (\d+)",
    "Morse": r"Morse fall score (\d+)", "hs-troponin": r"troponin I (\d+)", "BUN": r"BUN (\d+)",
    "WBC": r"WBC (\d+\.\d)", "platelets": r"platelets (\d+)", "ferritin": r"ferritin (\d+)", "TSAT": r"TSAT (\d+)%",
    "KCCQ": r"KCCQ-12 summary score was (\d+)", "6-minute walk": r"walked (\d+) m on", "JVP (admission)":
    r"JVP (?:was elevated to about|was about) (\d+)",
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

MED_RE = re.compile(r"^(?P<name>[a-z][a-z\- ]*?)\s+(?P<dose>\d+(?:\.\d+)?)(?:-\d+(?:\.\d+)?)?\s*"
                    r"(?P<unit>mg|mcg|mEq|units|g)\b(?P<rest>.*)$", re.I)


def per_day(rest: str) -> float | None:
    r = rest.lower()
    if "prn" in r:
        return None
    if "every other day" in r:
        return 0.5
    if "weekly" in r:
        return 1 / 7
    for pat, n in ((r"\bqid\b|\bq6h\b", 4), (r"\btid\b|\bq8h\b", 3), (r"\bbid\b|\bq12h\b", 2),
                   (r"\bdaily\b|\bnightly\b|\bonce\b|\bqhs\b|\bq24h\b", 1)):
        if re.search(pat, r):
            return n
    return None


def parse_med(s: str) -> dict:
    s = s.strip()
    m = MED_RE.match(s)
    if not m:
        return {"raw": s, "name": s.split()[0].lower(), "dose": None, "unit": None, "per_day": None}
    return {"raw": s, "name": m["name"].strip().lower(), "dose": float(m["dose"]), "unit": m["unit"],
            "per_day": per_day(m["rest"])}


def med_list(s) -> list[dict]:
    return [parse_med(x) for x in str(s).split(";") if x.strip() and str(s) != "nan"]


def has(meds: list[dict], names) -> list[dict]:
    names = (names,) if isinstance(names, str) else names
    return [m for m in meds if any(m["name"] == n or m["name"].startswith(n + " ") for n in names)]


def any_of(meds, names) -> bool:
    return any(m["name"].startswith(n) for m in meds for n in names)


def egfr_ckd_epi_2021(cr: float, age: int, sex: str) -> float:
    """CKD-EPI 2021 race-free creatinine equation (Inker et al., NEJM 2021)."""
    k, a = (0.7, -0.241) if sex == "F" else (0.9, -0.302)
    v = 142 * min(cr / k, 1) ** a * max(cr / k, 1) ** -1.200 * 0.9938 ** age
    return v * (1.012 if sex == "F" else 1.0)


def kdigo_g(gfr: float) -> str:
    return ("G1" if gfr >= 90 else "G2" if gfr >= 60 else "G3a" if gfr >= 45 else "G3b" if gfr >= 30
            else "G4" if gfr >= 15 else "G5")


def age_on(dob: date, when: date) -> int:
    return when.year - dob.year - ((when.month, when.day) < (dob.month, dob.day))


def cha2ds2_vasc(p) -> int:
    c = p.Comorbidities
    s = 1  # HF
    s += "HTN" in c
    s += 2 if p.Age >= 75 else 1 if p.Age >= 65 else 0
    s += "T2DM" in c
    s += 2 if "prior stroke" in c else 0
    s += any(x in c for x in ("prior MI", "PAD", "CAD"))
    s += p.Sex == "F"
    return s


def quad_rate(P) -> float:
    h = P[P.EF_pct <= 40]
    if h.empty:
        return float("nan")
    ok = h.Discharge_Meds.apply(lambda s: all(any_of(med_list(s), g) for g in
                                              (BETA_BLOCKERS_EB, ACEI + ARB + ARNI, MRA, SGLT2)))
    return 100 * ok.mean()


def documented(text: str, drug_words: tuple, reasons=r"held|hold|defer|not start|contraindicat|hypotension|"
                                                 r"hyperkal|potassium|eGFR|declin|intoleran|allerg|cost") -> bool:
    """True if a note mentions one of the drugs/classes near a reason for not giving it."""
    for w in drug_words:
        for m in re.finditer(re.escape(w), text, re.I):
            window = text[max(0, m.start() - 160): m.end() + 160]
            if re.search(reasons, window, re.I):
                return True
    return False


class Findings:
    def __init__(self):
        self.rows = []

    def add(self, pid, severity, rule, detail, source, layer):
        self.rows.append({"Patient_ID": pid, "Severity": severity, "Layer": layer, "Rule": rule,
                          "Detail": detail, "Source": source})


# ---------------------------------------------------------------------------
# A + B: guideline and dose rules on the structured medication lists
# ---------------------------------------------------------------------------

def check_meds(p, meds, when, gfr, cr, k, weight, notes_text, F: Findings):
    pid, c = p.Patient_ID, p.Comorbidities
    lab = f"{when} meds"
    A = "A guideline"
    B = "B dose"
    ef = p.EF_pct

    # Dose limits.
    for m in meds:
        lim = DOSE_LIMITS.get(m["name"])
        if not lim or m["dose"] is None:
            continue
        single, daily, unit, src = lim
        if m["unit"] != unit:
            F.add(pid, "REVIEW", "B1 unit", f"{lab}: {m['raw']} uses {m['unit']} (expected {unit})", src, B)
            continue
        if m["dose"] > single:
            F.add(pid, "MAJOR", "B2 single dose above max", f"{lab}: {m['raw']} (max {single} {unit})", src, B)
        if daily and m["per_day"] and m["dose"] * m["per_day"] > daily:
            F.add(pid, "MAJOR", "B3 daily dose above max",
                  f"{lab}: {m['raw']} = {m['dose'] * m['per_day']:g} {unit}/day (max {daily})", src, B)
    for m in has(meds, "carvedilol"):
        if m["per_day"] and weight <= 85 and m["dose"] * m["per_day"] > 50:
            F.add(pid, "MAJOR", "B4 carvedilol weight limit", f"{lab}: {m['raw']} with weight {weight} kg (max 25 mg BID if <=85 kg)", SRC_LABEL, B)
    for m in has(meds, "insulin glargine"):
        if m["dose"] and m["dose"] / weight > 1.0:
            F.add(pid, "REVIEW", "B5 basal insulin > 1 unit/kg", f"{lab}: {m['raw']} at {weight} kg", SRC_ADA, B)

    # Renal dosing.
    for m in has(meds, "metformin"):
        if gfr < 30:
            F.add(pid, "MAJOR", "B6 metformin eGFR < 30", f"{lab}: {m['raw']} with eGFR {gfr:.0f}", SRC_LABEL, B)
        elif gfr < 45 and m["per_day"] and m["dose"] * m["per_day"] > 1000:
            F.add(pid, "MINOR", "B7 metformin dose for eGFR 30-44",
                  f"{lab}: {m['raw']} with eGFR {gfr:.0f} (usual max 1000 mg/day)", SRC_LABEL + " / " + SRC_KDIGO, B)
    for m in has(meds, SGLT2):
        if gfr < 20:
            F.add(pid, "MAJOR", "B8 SGLT2i eGFR < 20", f"{lab}: {m['raw']} with eGFR {gfr:.0f}", SRC_LABEL, B)
    for m in has(meds, "sitagliptin"):
        want = 100 if gfr >= 45 else 50 if gfr >= 30 else 25
        if m["dose"] > want:
            F.add(pid, "MAJOR", "B9 sitagliptin renal dose", f"{lab}: {m['raw']} with eGFR {gfr:.0f} (max {want} mg)", SRC_LABEL, B)
    for m in has(meds, MRA):
        if gfr < 30:
            F.add(pid, "MAJOR", "A1 MRA with eGFR < 30", f"{lab}: {m['raw']} with eGFR {gfr:.0f}", SRC_HF, A)
        if k is not None and k > 5.0 and when == "home":
            dc_mra = has(med_list(p.Discharge_Meds), (m["name"],))
            if dc_mra and dc_mra[0]["dose"] * (dc_mra[0]["per_day"] or 1) >= m["dose"] * (m["per_day"] or 1):
                F.add(pid, "MINOR", "A2a MRA not reduced after admission K > 5.0",
                      f"admission K {k} on {m['raw']}; discharged on {dc_mra[0]['raw']} (reduce for K 5.0-5.5, "
                      f"hold for K > 5.5)", SRC_HF, A)
        elif k is not None and k > 5.0:
            F.add(pid, "MAJOR", "A2 MRA with K > 5.0", f"{lab}: {m['raw']} with K {k}", SRC_HF, A)
        elif k is not None and k == 5.0 and when == "discharge" and not has(med_list(p.Home_Meds), (m["name"],)):
            F.add(pid, "MINOR", "A2b MRA started with K exactly 5.0",
                  f"{lab}: {m['raw']} with K 5.0 (initiation requires K < 5.0)", SRC_HF, A)
        if m["name"] == "spironolactone" and 30 <= gfr < 50 and m["dose"] * (m["per_day"] or 1) > 12.5:
            F.add(pid, "MINOR", "B10 spironolactone dose for eGFR 30-49",
                  f"{lab}: {m['raw']} with eGFR {gfr:.0f} (label: 25 mg every other day)", SRC_LABEL, B)
    for m in has(meds, "apixaban"):
        crit = (p.Age >= 80) + (weight <= 60) + (cr >= 1.5)
        want = 2.5 if crit >= 2 else 5
        if m["dose"] != want:
            F.add(pid, "MAJOR", "B11 apixaban dose criteria",
                  f"{lab}: {m['raw']}; age {p.Age}, weight {weight} kg, Cr {cr} -> {want} mg BID", SRC_LABEL, B)
    if when == "discharge" and k is not None:
        for m in has(meds, "potassium chloride"):
            if k >= 5.0:
                F.add(pid, "MAJOR", "A3 K supplement with K >= 5.0", f"{m['raw']} with K {k}", SRC_HF, A)
            elif k >= 4.5 and any_of(meds, MRA):
                F.add(pid, "MINOR", "A4 K supplement + MRA with K >= 4.5", f"{m['raw']} with K {k}", SRC_HF, A)

    # Combinations.
    n_raas = sum(any_of(meds, g) for g in (ACEI, ARB, ARNI))
    if n_raas > 1:
        F.add(pid, "MAJOR", "A5 dual RAAS blockade", f"{lab}: ACEi/ARB/ARNI combined", SRC_HF, A)
    if any_of(meds, GLP1) and any_of(meds, DPP4):
        F.add(pid, "MINOR", "A6 GLP-1 RA + DPP-4i", f"{lab}: no added benefit", SRC_ADA, A)
    for drug_name, (sev, why, src) in HARMFUL_IN_HF.items():
        if any_of(meds, (drug_name,)):
            F.add(pid, sev, "A7 drug harmful in HF", f"{lab}: {drug_name}: {why}", src, A)
    if ef <= 40 and any_of(meds, NON_DHP_CCB):
        F.add(pid, "MAJOR", "A8 non-DHP CCB in HFrEF", f"{lab}: diltiazem/verapamil", SRC_HF, A)
    if any_of(meds, ("metoprolol tartrate", "atenolol")) and ef <= 40:
        F.add(pid, "MINOR", "A9 non-evidence-based beta-blocker in HFrEF", f"{lab}", SRC_HF, A)

    # Anticoagulation / antiplatelet.
    on_oac = any_of(meds, OAC)
    if "atrial fibrillation" in c and not on_oac:
        F.add(pid, "MAJOR", "A10 AF without anticoagulation",
              f"{lab}: CHA2DS2-VASc {cha2ds2_vasc(p)}", SRC_AF, A)
    if on_oac and any_of(meds, ("aspirin",)):
        F.add(pid, "MINOR", "A11 OAC + aspirin", f"{lab}: bleeding risk; OAC monotherapy preferred in stable ASCVD", SRC_AF, A)
    if any_of(meds, ("aspirin",)) and not any(x in c for x in ASCVD) and p.Age >= 70:
        F.add(pid, "MINOR", "A12 primary-prevention aspirin age >= 70", f"{lab}", SRC_ADA, A)

    # Statin.
    if not any_of(meds, STATINS):
        sev = "MINOR" if 40 <= p.Age <= 75 or any(x in c for x in ASCVD) else "REVIEW"
        F.add(pid, sev, "A13 diabetes without statin", f"{lab}: age {p.Age}", SRC_ADA, A)
    elif any(x in c for x in ASCVD):
        hi = [m for m in has(meds, STATINS) if (m["name"] == "atorvastatin" and m["dose"] >= 40)
              or (m["name"] == "rosuvastatin" and m["dose"] >= 20)]
        if not hi:
            F.add(pid, "MINOR", "A14 ASCVD without high-intensity statin", f"{lab}", SRC_ADA, A)

    if when != "discharge":
        return
    # Discharge GDMT (gaps only when no reason is documented).
    if ef <= 40:
        if not any_of(meds, BETA_BLOCKERS_EB) and not documented(notes_text, ("beta-blocker", "carvedilol", "metoprolol")):
            F.add(pid, "GAP", "A15 HFrEF without evidence-based beta-blocker", "no documented reason", SRC_HF, A)
        if not any_of(meds, ACEI + ARB + ARNI) and gfr >= 30 and (k or 0) <= 5.0 and \
                not documented(notes_text, ("losartan", "lisinopril", "sacubitril", "RAAS", "ARNI", "ACE")):
            F.add(pid, "GAP", "A16 HFrEF without ARNI/ACEi/ARB", "no documented reason", SRC_HF, A)
        if not any_of(meds, MRA) and gfr > 30 and (k or 0) < 5.0 and \
                not documented(notes_text, ("spironolactone", "MRA", "eplerenone")):
            F.add(pid, "GAP", "A17 HFrEF without MRA", "eligible (eGFR > 30, K < 5.0), no documented reason", SRC_HF, A)
    if gfr >= 20 and not any_of(meds, SGLT2) and not documented(notes_text, ("SGLT2", "empagliflozin", "dapagliflozin")):
        F.add(pid, "GAP" if ef <= 40 else "MINOR", "A18 SGLT2i not prescribed",
              f"EF {ef}%, eGFR {gfr:.0f}", SRC_HF + " (COR 1 HFrEF, 2a HFmrEF/HFpEF)", A)
    if p.HbA1c_pct >= 10 and not any_of(meds, ("insulin",) + GLP1):
        F.add(pid, "GAP", "A19 HbA1c >= 10% without insulin or GLP-1 RA", f"HbA1c {p.HbA1c_pct}%", SRC_ADA, A)


# ---------------------------------------------------------------------------
# C: structured data integrity
# ---------------------------------------------------------------------------

def check_structured(p, F: Findings):
    pid, C = p.Patient_ID, "C structured"
    for col, (lo, hi) in RANGES.items():
        v = p.get(col)
        if v is not None and not pd.isna(v) and not lo <= float(v) <= hi:
            F.add(pid, "MAJOR", "C1 physiologic range", f"{col} = {v} outside {lo}-{hi}", "physiology", C)
    sbp, dbp = map(int, str(p.BP_mmHg).split("/"))
    if not (60 <= sbp <= 260 and 30 <= dbp <= 160 and sbp > dbp):
        F.add(pid, "MAJOR", "C1 physiologic range", f"BP {p.BP_mmHg}", "physiology", C)
    spo2 = int(re.match(r"(\d+)", str(p.SpO2)).group(1))
    if not 70 <= spo2 <= 100:
        F.add(pid, "MAJOR", "C1 physiologic range", f"SpO2 {p.SpO2}", "physiology", C)
    if p.BNP_pg_mL < 100:
        F.add(pid, "REVIEW", "C2 BNP < 100 in acute HF", f"BNP {p.BNP_pg_mL}", SRC_HF, C)

    admit, dob = date.fromisoformat(p.Admit_Date), date.fromisoformat(p.DOB)
    if age_on(dob, admit) != p.Age:
        F.add(pid, "MAJOR", "C3 age vs DOB", f"Age {p.Age}, DOB {p.DOB}, admit {p.Admit_Date}", "arithmetic", C)
    if date.fromisoformat(p.Discharge_Date) != admit + timedelta(days=int(p.LOS_days)):
        F.add(pid, "MAJOR", "C4 discharge date vs LOS", f"{p.Admit_Date} + {p.LOS_days} != {p.Discharge_Date}", "arithmetic", C)

    for label, cr, stated in (("baseline", p.Creatinine_baseline, p.eGFR_baseline),
                              ("discharge", p.Discharge_Creatinine, p.Discharge_eGFR)):
        calc = egfr_ckd_epi_2021(cr, p.Age, p.Sex)
        if abs(calc - stated) > 1.5:
            F.add(pid, "MAJOR", "C5 eGFR recomputation",
                  f"{label}: stated {stated}, CKD-EPI 2021 gives {calc:.1f} (Cr {cr}, {p.Age}{p.Sex})", SRC_KDIGO, C)
    listed = re.search(r"CKD (\w+)", p.Comorbidities)
    g = kdigo_g(p.eGFR_baseline)
    if listed and ("G" + listed.group(1)) != g:
        sev = "REVIEW" if g in ("G1", "G2") else "MAJOR"  # CKD G1-2 needs albuminuria, not checkable here
        F.add(pid, sev, "C6 CKD stage vs eGFR", f"listed CKD {listed.group(1)}, eGFR {p.eGFR_baseline} = {g}", SRC_KDIGO, C)
    if not listed and p.eGFR_baseline < 60:
        F.add(pid, "MAJOR", "C6 CKD stage vs eGFR", f"eGFR {p.eGFR_baseline} ({g}) but CKD not listed", SRC_KDIGO, C)

    ef = p.EF_pct
    want = "HFrEF" if ef <= 40 else "HFmrEF" if ef <= 49 else "HFpEF"
    if not p.HF_Type.startswith(want):
        F.add(pid, "MAJOR", "C7 HF type vs EF", f"{p.HF_Type} with EF {ef}%", SRC_HF + " (universal definition)", C)
    if "ischemic" in p.HF_Type and "non-ischemic" not in p.HF_Type and not re.search(r"CAD|prior MI", p.Comorbidities):
        F.add(pid, "MAJOR", "C8 ischemic cardiomyopathy without CAD", p.Comorbidities, SRC_HF, C)
    if "non-ischemic" in p.HF_Type and re.search(r"CAD|prior MI", p.Comorbidities):
        F.add(pid, "REVIEW", "C8 non-ischemic label with CAD/MI", p.Comorbidities, SRC_HF, C)
    anemic = p.Hemoglobin_g_dL < (13 if p.Sex == "M" else 12)
    if anemic != ("anemia" in p.Comorbidities):
        F.add(pid, "MINOR", "C9 anemia listing vs Hgb", f"Hgb {p.Hemoglobin_g_dL} ({p.Sex})", SRC_WHO, C)
    if (p.BMI >= 30) != ("obesity" in p.Comorbidities):
        F.add(pid, "MINOR", "C10 obesity listing vs BMI", f"BMI {p.BMI}", "WHO BMI classes", C)
    bmi_calc = p.Weight_kg / (p.Height_cm / 100) ** 2
    if abs(bmi_calc - p.BMI) > 1.0:
        F.add(pid, "MAJOR", "C11 BMI vs height/weight", f"BMI {p.BMI}, calculated {bmi_calc:.1f}", "arithmetic", C)
    if not (p.Creatinine_peak >= p.Creatinine_baseline and p.Creatinine_peak >= p.Discharge_Creatinine):
        F.add(pid, "MAJOR", "C12 creatinine peak", f"baseline {p.Creatinine_baseline}, peak {p.Creatinine_peak}, "
                                                    f"discharge {p.Discharge_Creatinine}", "arithmetic", C)
    loss = p.Weight_kg - p.Discharge_Weight_kg
    if loss <= 0:
        F.add(pid, "MAJOR", "C13 no weight loss after diuresis", f"{p.Weight_kg} -> {p.Discharge_Weight_kg} kg", SRC_HF, C)
    elif loss / p.Weight_kg > 0.12:
        F.add(pid, "REALISM", "C14 large in-hospital weight loss",
              f"{loss:.1f} kg ({100 * loss / p.Weight_kg:.0f}% of body weight)", "DOSE / ADHERE", C)
    for flag in ("ESRD_Dialysis", "LVAD_OHT"):
        if str(p.get(flag)).strip().lower() in ("true", "yes", "1"):
            F.add(pid, "MAJOR", "C15 excluded patient in final cohort", flag, "cohort definition", C)


# ---------------------------------------------------------------------------
# D: note cross-checks (any note, free text)
# ---------------------------------------------------------------------------

DOSE_IN_TEXT = re.compile(r"\b(" + "|".join(sorted(map(re.escape, DOSE_LIMITS), key=len, reverse=True)) +
                          r")\s+(\d+(?:\.\d+)?)(?:-\d+(?:\.\d+)?)?\s*(mg|mcg|mEq|units)\b(\s+IV)?", re.I)


def check_notes(p, notes, F: Findings):
    pid, D = p.Patient_ID, "D notes"
    last, first = [s.strip().title() for s in p.Name.split(",")]
    wrong_title = "Ms." if p.Sex == "M" else "Mr."
    wrong_pron = r"\b(she|her|hers|herself)\b" if p.Sex == "M" else r"\b(he|his|him|himself)\b"
    admit, dc = date.fromisoformat(p.Admit_Date), date.fromisoformat(p.Discharge_Date)
    dob = date.fromisoformat(p.DOB)
    allergy_drugs = [d for k, ds in ALLERGY_CLASSES.items() if k in str(p.Allergies).lower() for d in ds]
    seen = set()

    def once(rule, sev, detail, src):
        if rule not in seen:
            seen.add(rule)
            F.add(pid, sev, rule, detail, src, D)

    for _, r in notes.iterrows():
        t, tag = str(r.Note_Text), f"{r.Note_Type} {r.Note_ID}"
        if str(p.MRN) not in t or p.Patient_ID not in t or str(r.Encounter_ID) not in t or last.lower() not in t.lower():
            once("D1 identifiers missing", "MAJOR", f"{tag}: name/MRN/patient ID/encounter ID not all present", "documentation")
        for m in re.finditer(r"\b(?:LV)?EF(?: of| is unchanged at)? (\d{1,2})%", t):
            if int(m.group(1)) != p.EF_pct:
                once("D2 EF in note differs", "MAJOR", f"{tag}: EF {m.group(1)}% vs {p.EF_pct}%", "internal consistency")
        if re.search(wrong_pron, t, re.I) or f"{wrong_title} {last}" in t:
            once("D3 sex/pronoun/title", "MAJOR", f"{tag}: pronoun or title inconsistent with sex {p.Sex}", "internal consistency")
        for m in re.finditer(r"(?:dilated|enlarged) LA \(LAVI (\d+)", t):
            if int(m.group(1)) <= 34:
                once("D12 LA called dilated with normal LAVI", "MAJOR", f"{tag}: LAVI {m.group(1)} (normal <= 34)",
                     "ASE 2016 diastolic function guideline")
        m = re.search(r"grade II diastolic dysfunction[^.]*?E/e' (\d+)", t)
        lavi = re.search(r"LAVI (\d+)", t)
        if m and int(m.group(1)) <= 14 and not (lavi and int(lavi.group(1)) > 34):
            once("D13 grade II diastolic dysfunction unsupported", "MAJOR",
                 f"{tag}: E/e' {m.group(1)} without LAVI > 34", "ASE 2016 diastolic function guideline")
        nd = date.fromisoformat(str(r.Note_Date)[:10])
        if nd < dob:
            once("D4 note before birth", "MAJOR", tag, "timeline")
        if r.Encounter_Type == "Inpatient" and not admit <= nd <= dc:
            once("D5 inpatient note outside stay", "MAJOR", f"{tag}: {nd}", "timeline")
        for d in allergy_drugs:
            if re.search(rf"\b{d}\b", t, re.I) and not re.search(rf"allergic to [^.]*{d}", t, re.I):
                once("D6 allergen prescribed/mentioned", "MAJOR", f"{tag}: {d} with allergy {p.Allergies}", "allergy check")
        for m in DOSE_IN_TEXT.finditer(t):
            name, dose, unit, iv = m.group(1).lower(), float(m.group(2)), m.group(3), m.group(4)
            single = DOSE_LIMITS[name][0]
            if iv and name in IV_LOOP_SINGLE_REVIEW and dose > IV_LOOP_SINGLE_REVIEW[name]:
                once(f"D7 high IV {name} dose", "REVIEW", f"{tag}: {m.group(0)}", SRC_HF)
            elif unit.lower() == DOSE_LIMITS[name][2].lower() and dose > single and not iv:
                once("D8 dose in note above max", "MAJOR", f"{tag}: {m.group(0)} (max single {single})", DOSE_LIMITS[name][3])
    all_text = " ".join(notes.Note_Text.astype(str))
    if "anemia" in p.Comorbidities and "ferritin" not in all_text:
        once("D9 anemia in HF without iron studies", "GAP", "no ferritin/TSAT documented", SRC_HF)
    m = re.search(r"ferritin (\d+) ng/mL and TSAT (\d+)%", all_text)
    if m:
        fer, tsat = int(m.group(1)), int(m.group(2))
        deficient = fer < 100 or (fer < 300 and tsat < 20)
        if deficient and p.EF_pct <= 49 and "ferric" not in all_text and "iron" not in p.Discharge_Meds:
            once("D10 iron deficiency untreated", "GAP", f"ferritin {fer}, TSAT {tsat}%", SRC_HF)
        if not deficient and ("ferric carboxymaltose" in all_text or "ferrous" in p.Discharge_Meds):
            once("D11 iron given without deficiency", "MINOR", f"ferritin {fer}, TSAT {tsat}%", SRC_HF)
    return all_text


# ---------------------------------------------------------------------------
# E + F: realism and variety
# ---------------------------------------------------------------------------

def benchmarks(P) -> pd.DataFrame:
    rows = []
    for name, fn, lo, hi, ref in BENCHMARKS:
        v = fn(P)
        status = "n/a" if pd.isna(v) else "within band" if lo <= v <= hi else "OUTSIDE band (REALISM)"
        rows.append({"Metric": name, "Synthetic": None if pd.isna(v) else round(float(v), 1),
                     "Band_low": lo, "Band_high": hi, "Status": status, "Reference (approximate)": ref})
    return pd.DataFrame(rows)


def measurement_variety(N) -> pd.DataFrame:
    rows = []
    for label, pat in MEASUREMENTS.items():
        vals = [v for t in N.Note_Text.astype(str) for v in re.findall(pat, t)]
        if not vals:
            continue
        cnt = Counter(vals)
        top, top_n = cnt.most_common(1)[0]
        share = top_n / len(vals)
        rows.append({"Measurement": label, "Mentions": len(vals), "Distinct_values": len(cnt),
                     "Most_common": top, "Most_common_share_%": round(100 * share, 1),
                     "Flag": "REALISM: near-constant" if len(vals) >= 10 and (share >= 0.8 or len(cnt) <= 2) else ""})
    return pd.DataFrame(rows)


def template_reuse(N, P) -> tuple[pd.DataFrame, pd.DataFrame]:
    names = {pid: [s.strip().title() for s in n.split(",")] for pid, n in zip(P.Patient_ID, P.Name)}

    def mask(t, pid):
        for nm in names.get(pid, []):
            t = re.sub(re.escape(nm), "<NAME>", t, flags=re.I)
        t = re.sub(r"\d+(?:[.\-/]\d+)*", "#", t)
        return t

    sent_notes = defaultdict(set)
    per_type = defaultdict(list)
    for _, r in N.iterrows():
        body = mask(str(r.Note_Text), r.Patient_ID)
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body) if len(s.strip()) > 25]
        per_type[r.Note_Type].append((r.Note_ID, sents))
        for s in sents:
            sent_notes[s].add(r.Note_ID)
    summary = []
    for nt, items in per_type.items():
        n_notes = len(items)
        total = sum(len(s) for _, s in items)
        boiler = sum(1 for _, ss in items for s in ss if len(sent_notes[s]) >= max(3, 0.3 * n_notes))
        summary.append({"Note_Type": nt, "Notes": n_notes, "Sentences": total,
                        "Boilerplate_sentence_%": round(100 * boiler / max(total, 1), 1)})
    top = sorted(sent_notes.items(), key=lambda kv: -len(kv[1]))[:25]
    top_df = pd.DataFrame([{"Sentence (masked)": s, "Notes_containing": len(ids),
                            "Share_of_all_notes_%": round(100 * len(ids) / len(N), 1)} for s, ids in top])
    return pd.DataFrame(summary).sort_values("Boilerplate_sentence_%", ascending=False), top_df


# ---------------------------------------------------------------------------
# G: optional local LLM triage (Ollama)
# ---------------------------------------------------------------------------

def llm_triage(model, P, N, n_notes, seed) -> pd.DataFrame:
    rng = random.Random(seed)
    idx = rng.sample(list(N.index), min(n_notes, len(N)))
    rows = []
    schema = {"type": "object", "properties": {"clinical_error": {"type": "boolean"},
                                                "severity": {"type": "string", "enum": ["none", "minor", "major"]},
                                                "explanation": {"type": "string"}},
              "required": ["clinical_error", "severity", "explanation"]}
    for i in idx:
        r = N.loc[i]
        p = P[P.Patient_ID == r.Patient_ID].iloc[0]
        facts = (f"Age {p.Age} {p.Sex}; {p.HF_Type} EF {p.EF_pct}%; comorbidities: {p.Comorbidities}; "
                 f"baseline eGFR {p.eGFR_baseline}; discharge eGFR {p.Discharge_eGFR}, K {p.Discharge_Potassium}; "
                 f"discharge meds: {p.Discharge_Meds}")
        prompt = ("You are a cardiologist reviewing a SYNTHETIC clinical note for clinical errors (wrong drug, wrong "
                  "dose, contraindication, values inconsistent with the facts). Ignore style. Report only definite "
                  f"errors.\nPATIENT FACTS: {facts}\nNOTE ({r.Note_Type}):\n{r.Note_Text}")
        body = json.dumps({"model": model, "stream": False, "format": schema, "options": {"temperature": 0},
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        try:
            req = urllib.request.Request("http://localhost:11434/api/chat", body, {"Content-Type": "application/json"})
            out = json.loads(json.loads(urllib.request.urlopen(req, timeout=300).read())["message"]["content"])
        except Exception as e:  # noqa: BLE001 - triage is best-effort
            out = {"clinical_error": None, "severity": "error", "explanation": f"LLM call failed: {e}"}
        rows.append({"Note_ID": r.Note_ID, "Patient_ID": r.Patient_ID, "Note_Type": r.Note_Type, **out})
        print(f"  LLM {len(rows)}/{len(idx)} {r.Note_ID}: {out.get('severity')}")
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def load(path):
    x = pd.read_excel(path, sheet_name=None, keep_default_na=False, na_values=[""])
    P, N = x["Patients"], x["Encounters_Notes"]
    for col in ("Admit_Date", "DOB", "Discharge_Date"):
        P[col] = P[col].astype(str).str[:10]
    N["Note_Date"] = N["Note_Date"].astype(str).str[:10]
    return P, N


def cmd_check(args):
    P, N = load(args.file)
    F = Findings()
    for _, p in P.iterrows():
        notes = N[N.Patient_ID == p.Patient_ID]
        check_structured(p, F)
        text = check_notes(p, notes, F)
        check_meds(p, med_list(p.Home_Meds), "home", p.eGFR_baseline, p.Creatinine_baseline, p.Potassium_mEq_L,
                   p.Weight_kg, text, F)
        check_meds(p, med_list(p.Discharge_Meds), "discharge", p.Discharge_eGFR, p.Discharge_Creatinine,
                   p.Discharge_Potassium, p.Discharge_Weight_kg, text, F)

    findings = pd.DataFrame(F.rows, columns=["Patient_ID", "Severity", "Layer", "Rule", "Detail", "Source"])
    bench = benchmarks(P)
    variety = measurement_variety(N)
    reuse, top_sent = template_reuse(N, P)
    order = ["MAJOR", "GAP", "MINOR", "REVIEW", "REALISM"]
    sev_counts = findings.Severity.value_counts().reindex(order, fill_value=0)
    pts_major = findings[findings.Severity == "MAJOR"].Patient_ID.nunique()
    summary = pd.DataFrame([
        ("File", Path(args.file).name), ("Patients", len(P)), ("Notes", len(N)),
        *[(f"Findings: {s}", int(sev_counts[s])) for s in order],
        ("Patients with >= 1 MAJOR finding", pts_major),
        ("Benchmarks outside real-world band", int((bench.Status.str.startswith("OUTSIDE")).sum())),
        ("Near-constant measurements", int((variety.Flag != "").sum()) if not variety.empty else 0),
        ("Interpretation", "Automated checks bound errors that rules can express. They do not replace clinician "
                           "review; use the 'review' and 'score' commands for that."),
    ], columns=["Item", "Value"])
    by_rule = (findings.groupby(["Severity", "Rule"]).agg(Count=("Patient_ID", "size"),
                                                          Patients=("Patient_ID", "nunique"),
                                                          Example=("Detail", "first")).reset_index()
               if not findings.empty else pd.DataFrame())
    if not by_rule.empty:
        by_rule["o"] = by_rule.Severity.map({s: i for i, s in enumerate(order)})
        by_rule = by_rule.sort_values(["o", "Count"], ascending=[True, False]).drop(columns="o")

    sheets = {"Summary": summary, "Findings_by_rule": by_rule, "Findings": findings, "Benchmarks": bench,
              "Measurement_variety": variety, "Boilerplate_by_type": reuse, "Top_repeated_sentences": top_sent}
    if args.llm:
        print(f"LLM triage with {args.llm} on {args.llm_notes} notes (local Ollama)...")
        sheets["LLM_triage"] = llm_triage(args.llm, P, N, args.llm_notes, args.seed)
    out = args.out or Path(args.file).with_name(f"verification_report_{Path(args.file).stem}.xlsx")
    write_book(out, sheets)

    print(f"\nChecked {len(P)} patients / {len(N)} notes -> {out}")
    print(summary.iloc[3:-1].to_string(index=False, header=False))
    if not by_rule.empty:
        print("\nFindings by rule:")
        print(by_rule[["Severity", "Rule", "Count", "Patients"]].to_string(index=False))
    print("\nReal-world benchmarks:")
    print(bench[["Metric", "Synthetic", "Band_low", "Band_high", "Status"]].to_string(index=False))
    if not variety.empty and (variety.Flag != "").any():
        print("\nNear-constant measurements:")
        print(variety[variety.Flag != ""][["Measurement", "Mentions", "Distinct_values", "Most_common"]].to_string(index=False))


RUBRIC_YN = ["Major_Error", "Minor_Error", "Realism_Issue"]
CATEGORIES = ["", "Medication choice", "Dose", "Lab values / vitals", "Diagnosis / staging", "Plan does not follow findings",
              "Timeline / dates", "Internal inconsistency", "Documentation / wording", "Other"]
INSTRUCTIONS = [
    ("Purpose", "Independent clinical review of SYNTHETIC records. Judge whether each record could appear in a real "
                "chart and whether the care is clinically correct."),
    ("Blinding", "Review independently. Do not discuss with the other reviewer until both files are complete. "
                 "Automated check results are intentionally not shown."),
    ("Major_Error", "Yes = would be unsafe, contraindicated, clearly wrong treatment/dose, or values that cannot "
                    "coexist (e.g., MRA with K 5.8, wrong apixaban dose, EF contradicts HF type)."),
    ("Minor_Error", "Yes = suboptimal or debatable but not unsafe (e.g., missed opportunity, imprecise wording "
                    "with clinical meaning)."),
    ("Realism_Issue", "Yes = clinically acceptable but would not look like a real chart (too tidy, implausible "
                      "values, repetitive phrasing, unusual workflow)."),
    ("Error_Category", "Pick the best-fitting category when any box is Yes."),
    ("Comment", "Briefly describe each error so it can be fixed in the generator."),
    ("Overall_Clinically_Plausible", "Patient sheet only: overall judgement for the whole record."),
]


def stratified_sample(P, n, seed):
    rng = random.Random(seed)
    P = P.assign(_hf=P.HF_Type.str.split().str[0],
                 _ckd=pd.cut(P.eGFR_baseline, [-1, 29.99, 59.99, 999], labels=["<30", "30-59", ">=60"]).astype(str))
    groups = {k: list(g.Patient_ID) for k, g in P.groupby(["_hf", "_ckd"])}
    n = min(n, len(P))
    alloc = {k: max(1, round(n * len(v) / len(P))) for k, v in groups.items()}
    while sum(alloc.values()) > n:
        k = max(alloc, key=lambda k: alloc[k])
        alloc[k] -= 1
    chosen = [pid for k, v in groups.items() for pid in rng.sample(v, min(alloc[k], len(v)))]
    rest = [pid for pid in P.Patient_ID if pid not in chosen]
    chosen += rng.sample(rest, n - len(chosen)) if len(chosen) < n else []
    rng.shuffle(chosen)
    return chosen


def cmd_review(args):
    from openpyxl import load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    P, N = load(args.file)
    chosen = stratified_sample(P, args.n, args.seed)
    rid = {pid: f"R{i + 1:03d}" for i, pid in enumerate(chosen)}
    cols = ["Patient_ID", "Age", "Sex", "HF_Type", "EF_pct", "Comorbidities", "Allergies", "Home_Meds", "BP_mmHg",
            "HR_bpm", "SpO2", "Weight_kg", "BMI", "BNP_pg_mL", "HbA1c_pct", "Potassium_mEq_L", "Creatinine_baseline",
            "eGFR_baseline", "Creatinine_peak", "Hemoglobin_g_dL", "LOS_days", "Discharge_Weight_kg",
            "Discharge_Creatinine", "Discharge_eGFR", "Discharge_Potassium", "Discharge_Meds"]
    pts = P[P.Patient_ID.isin(chosen)][cols].copy()
    pts.insert(0, "Review_ID", pts.Patient_ID.map(rid))
    pts = pts.sort_values("Review_ID")
    for c in ["Overall_Clinically_Plausible"] + RUBRIC_YN + ["Error_Category", "Comment"]:
        pts[c] = ""
    nts = N[N.Patient_ID.isin(chosen)][["Patient_ID", "Note_ID", "Encounter_ID", "Note_Date", "Note_Type", "Note_Text"]].copy()
    if args.notes_per_patient:
        rng = random.Random(args.seed)
        keep = []
        for _, g in nts.groupby("Patient_ID"):
            must = list(g[g.Note_Type.isin(["H&P Note", "Discharge Summary"])].index)
            others = [i for i in g.index if i not in must]
            keep += must + rng.sample(others, max(0, min(len(others), args.notes_per_patient - len(must))))
        nts = nts.loc[sorted(keep)]
    nts.insert(0, "Review_ID", nts.Patient_ID.map(rid))
    nts = nts.sort_values(["Review_ID", "Note_Date", "Note_ID"])
    for c in RUBRIC_YN + ["Error_Category", "Comment"]:
        nts[c] = ""

    stem = Path(args.file).stem
    outs = []
    for reviewer in ("A", "B"):
        out = Path(args.file).with_name(f"clinician_review_{reviewer}_{stem}.xlsx")
        write_book(out, {"Instructions": pd.DataFrame([("Reviewer", reviewer)] + INSTRUCTIONS, columns=["Item", "Guidance"]),
                         "Patients": pts, "Notes": nts})
        wb = load_workbook(out)
        yel = PatternFill("solid", fgColor="FFF2CC")
        for name, df in (("Patients", pts), ("Notes", nts)):
            ws = wb[name]
            ws.freeze_panes = "C2"
            yn = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
            cat = DataValidation(type="list", formula1='"' + ",".join(c for c in CATEGORIES if c) + '"', allow_blank=True)
            ws.add_data_validation(yn)
            ws.add_data_validation(cat)
            for j, col in enumerate(df.columns, start=1):
                letter = ws.cell(1, j).column_letter
                ws.cell(1, j).font = Font(bold=True)
                rng_ = f"{letter}2:{letter}{len(df) + 1}"
                if col in RUBRIC_YN or col == "Overall_Clinically_Plausible":
                    yn.add(rng_)
                elif col == "Error_Category":
                    cat.add(rng_)
                if col in RUBRIC_YN + ["Overall_Clinically_Plausible", "Error_Category", "Comment"]:
                    ws.cell(1, j).fill = yel
                    ws.column_dimensions[letter].width = 40 if col == "Comment" else 16
                elif col in ("Note_Text",):
                    ws.column_dimensions[letter].width = 110
                elif col in ("Home_Meds", "Discharge_Meds", "Comorbidities"):
                    ws.column_dimensions[letter].width = 45
                else:
                    ws.column_dimensions[letter].width = 13
            wrap_cols = {j for j, c in enumerate(df.columns, start=1) if c in ("Note_Text", "Home_Meds", "Discharge_Meds", "Comorbidities", "Comment")}
            for row in ws.iter_rows(min_row=2):
                for cell in row:
                    if cell.column in wrap_cols:
                        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws = wb["Instructions"]
        ws.column_dimensions["A"].width = 30
        ws.column_dimensions["B"].width = 120
        for row in ws.iter_rows(min_row=2):
            row[1].alignment = Alignment(wrap_text=True, vertical="top")
        wb.save(out)
        outs.append(out)
    strata = P[P.Patient_ID.isin(chosen)].assign(HF=lambda d: d.HF_Type.str.split().str[0],
                                                   eGFR=lambda d: pd.cut(d.eGFR_baseline, [-1, 29.99, 59.99, 999],
                                                                         labels=["<30", "30-59", ">=60"]))
    print(f"Sampled {len(chosen)} patients ({len(nts)} notes), stratified by HF type x eGFR:")
    print(pd.crosstab(strata.HF, strata.eGFR).to_string())
    for o in outs:
        print(f"  wrote {o}")
    print("Send one file to each reviewer; then run: python verify_clinical_accuracy.py score <A> <B>")


def kappa(a: list[str], b: list[str]) -> float:
    n = len(a)
    if n == 0:
        return float("nan")
    po = sum(x == y for x, y in zip(a, b)) / n
    cats = set(a) | set(b)
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in cats)
    return float("nan") if pe == 1 else (po - pe) / (1 - pe)


def _log_binom_pmf(k, n, p):
    if p <= 0:
        return 0.0 if k == 0 else -math.inf
    if p >= 1:
        return 0.0 if k == n else -math.inf
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1) + k * math.log(p) + (n - k) * math.log1p(-p)


def _binom_cdf(k, n, p):
    return sum(math.exp(_log_binom_pmf(i, n, p)) for i in range(0, k + 1))


def clopper_pearson(k, n, alpha=0.05):
    """Exact two-sided (1 - alpha) CI for a binomial proportion, by bisection."""
    def root(f, target, increasing):
        lo, hi = 0.0, 1.0
        for _ in range(100):
            mid = (lo + hi) / 2
            if (f(mid) < target) == increasing:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2
    # lower: P(X >= k | p) = alpha/2 (increasing in p); upper: P(X <= k | p) = alpha/2 (decreasing in p)
    lower = 0.0 if k == 0 else root(lambda p: 1 - _binom_cdf(k - 1, n, p), alpha / 2, True)
    upper = 1.0 if k == n else root(lambda p: _binom_cdf(k, n, p), alpha / 2, False)
    return lower, upper


def cmd_score(args):
    a = pd.read_excel(args.a, sheet_name=None, keep_default_na=False)
    b = pd.read_excel(args.b, sheet_name=None, keep_default_na=False)
    rows, rates, adjud = [], [], []
    for sheet, key in (("Patients", "Review_ID"), ("Notes", "Note_ID")):
        A, B = a[sheet].set_index(key), b[sheet].set_index(key)
        common = A.index.intersection(B.index)
        fields = (["Overall_Clinically_Plausible"] if sheet == "Patients" else []) + RUBRIC_YN
        done = [i for i in common if all(str(A.at[i, f]).strip() and str(B.at[i, f]).strip() for f in RUBRIC_YN)]
        for f in fields:
            va = [str(A.at[i, f]).strip().title() for i in done]
            vb = [str(B.at[i, f]).strip().title() for i in done]
            rows.append({"Level": sheet, "Field": f, "Rated_by_both": len(done),
                         "Reviewer_A_Yes": va.count("Yes"), "Reviewer_B_Yes": vb.count("Yes"),
                         "Percent_agreement": round(100 * sum(x == y for x, y in zip(va, vb)) / max(len(done), 1), 1),
                         "Cohen_kappa": round(kappa(va, vb), 3)})
            if f in RUBRIC_YN:
                either = sum(x == "Yes" or y == "Yes" for x, y in zip(va, vb))
                both = sum(x == "Yes" and y == "Yes" for x, y in zip(va, vb))
                for label, k in (("either reviewer (conservative)", either), ("both reviewers", both)):
                    lo, hi = clopper_pearson(k, len(done)) if done else (float("nan"),) * 2
                    rates.append({"Level": sheet, "Error": f, "Counted_when": label, "k": k, "n": len(done),
                                  "Rate_%": round(100 * k / max(len(done), 1), 2),
                                  "95%_CI_low_%": round(100 * lo, 2), "95%_CI_high_%": round(100 * hi, 2),
                                  "Note": (f"zero events: rule of three gives <= {100 * 3 / len(done):.1f}%"
                                           if k == 0 and done else "")})
                for i, x, y in zip(done, va, vb):
                    if x != y:
                        adjud.append({"Level": sheet, "ID": i, "Field": f, "Reviewer_A": x, "Reviewer_B": y,
                                      "A_category": A.at[i, "Error_Category"], "A_comment": A.at[i, "Comment"],
                                      "B_category": B.at[i, "Error_Category"], "B_comment": B.at[i, "Comment"],
                                      "Consensus (fill in)": ""})
        cats = Counter(str(v) for df in (A.loc[done], B.loc[done]) for v in df.Error_Category if str(v).strip())
        for cname, cnt in cats.most_common():
            rates.append({"Level": sheet, "Error": "category: " + cname, "Counted_when": "mentions (A+B)", "k": cnt,
                          "n": None, "Rate_%": None, "95%_CI_low_%": None, "95%_CI_high_%": None, "Note": ""})
    agree, rate_df, adj = pd.DataFrame(rows), pd.DataFrame(rates), pd.DataFrame(adjud)
    out = args.out or Path(args.a).with_name("clinician_review_scores.xlsx")
    write_book(out, {"Agreement": agree, "Error_rates": rate_df, "Adjudicate": adj})
    print(agree.to_string(index=False))
    print()
    print(rate_df[rate_df.n.notna()].to_string(index=False))
    print(f"\n{len(adj)} disagreements to adjudicate. Wrote {out}")
    print("Kappa guide (Landis & Koch): <0.20 slight, 0.21-0.40 fair, 0.41-0.60 moderate, 0.61-0.80 substantial, >0.80 almost perfect.")


def write_book(out: Path, sheets: dict):
    import time
    try:
        writer = pd.ExcelWriter(out, engine="openpyxl")
    except PermissionError:
        out = out.with_name(f"{out.stem}_{time.strftime('%Y%m%d_%H%M%S')}{out.suffix}")
        print(f"File locked (open in Excel?); writing {out.name} instead.")
        writer = pd.ExcelWriter(out, engine="openpyxl")
    with writer:
        for name, df in sheets.items():
            (df if not df.empty else pd.DataFrame({"(none)": []})).to_excel(writer, sheet_name=name[:31], index=False)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="automated clinical checks -> Excel report")
    c.add_argument("file", type=Path)
    c.add_argument("--out", type=Path)
    c.add_argument("--llm", help="optional local Ollama model for triage, e.g. qwen2.5:7b")
    c.add_argument("--llm-notes", type=int, default=30)
    c.add_argument("--seed", type=int, default=1)
    r = sub.add_parser("review", help="build blinded clinician-review workbooks (A and B)")
    r.add_argument("file", type=Path)
    r.add_argument("--n", type=int, default=60, help="patients to sample (60 with zero major errors -> <5%% upper bound)")
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--notes-per-patient", type=int, default=0,
                   help="cap notes per patient (H&P and discharge summary always kept); 0 = all notes")
    s = sub.add_parser("score", help="score two completed review workbooks")
    s.add_argument("a", type=Path)
    s.add_argument("b", type=Path)
    s.add_argument("--out", type=Path)
    args = ap.parse_args()
    {"check": cmd_check, "review": cmd_review, "score": cmd_score}[args.cmd](args)


if __name__ == "__main__":
    main()
