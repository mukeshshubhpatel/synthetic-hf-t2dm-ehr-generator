"""
Synthetic heart-failure (HF) + T2DM EHR cohort, version 2.

Builds on the 50-patient sample (synthetic_hf_cohort_50patients.xlsx):
  - keeps the 50 sample patients (IDs, MRNs, names, vitals, labs, admission dates)
    and corrects clinical errors in them (every change is logged),
  - adds new patients (default 20) generated with the same clinical rules,
  - gives each patient a variable number of encounters (2-8) and detailed notes:
    pre-admission visits, the index HF admission (ED note, H&P, a progress note for
    each day of the stay, discharge summary) and post-discharge follow-up.
  - varies note wording and layout, and adds extra clinically consistent details
    to a random subset of notes.

Clinical logic (all derived from one source of truth per patient, so notes and
structured data always agree):
  - eGFR by CKD-EPI 2021 (race-free); CKD stage from eGFR.
  - Metformin: full dose if eGFR >= 45, max 1000 mg/day if 30-44, stopped if < 30.
  - Apixaban 2.5 mg BID only with 2 of: age >= 80, weight <= 60 kg, Cr >= 1.5.
  - No aspirin on top of an anticoagulant; aspirin only with ASCVD.
  - HFrEF discharge GDMT: beta-blocker, RAAS inhibitor, MRA (eGFR >= 30, K <= 5.0),
    SGLT2 inhibitor (eGFR >= 20); anything not started has a documented reason.
  - Potassium chloride only when K < 4.0; RAAS/MRA held when K >= 5.5.
  - Daily weight loss matches net fluid balance; creatinine and potassium trend
    day by day and match the structured peak / discharge values.

Every patient is checked by rule_check(); a failure is reported in the Validation sheet.

Run with: python EHR_synth_dec_1_v2.py [--new 20] [--seed 7] [--out FILE.xlsx]
"""
from __future__ import annotations

import argparse
import random
import re
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from EHR_synth_dec_1_v1 import FIRST_NAMES, LAST_NAMES

NAME_SEX = {n: s for s, names in FIRST_NAMES.items() for n in names}
NAME_SEX.update({n: "F" for n in ["Angela", "Deborah", "Stephanie", "Amanda", "Melissa", "Rebecca", "Emily"]})
NAME_SEX.update({n: "M" for n in ["Timothy", "Joshua", "Brian", "Kevin", "Jason", "Gary", "Larry"]})

HERE = Path(__file__).parent
SAMPLE = HERE / "synthetic_hf_cohort_50patients.xlsx"

EF_DEFINITION = {"HFrEF": (0, 40), "HFmrEF": (41, 49), "HFpEF": (50, 100)}
ASCVD = {"CAD", "prior MI", "PAD", "prior stroke"}
HF_LABEL = {
    "HFrEF (ischemic)": "heart failure with reduced ejection fraction (ischemic cardiomyopathy)",
    "HFrEF (non-ischemic)": "heart failure with reduced ejection fraction (non-ischemic cardiomyopathy)",
    "HFmrEF": "heart failure with mildly reduced ejection fraction",
    "HFpEF": "heart failure with preserved ejection fraction",
}

FREQ_PER_DAY = {"daily": 1, "nightly": 1, "bid": 2, "tid": 3, "qid": 4}
# Usual maximum adult daily oral doses (mg).
MAX_DAILY_MG = {
    "furosemide": 600, "atorvastatin": 80, "aspirin": 325, "metformin": 2550,
    "losartan": 150, "lisinopril": 80, "amlodipine": 10, "carvedilol": 100,
    "apixaban": 10, "spironolactone": 50, "empagliflozin": 25, "linagliptin": 5,
    "allopurinol": 800, "metoprolol": 200,
}

# Precipitant sentence (as written in the sample notes), discharge action.
PRECIPITANTS = [
    ("Reports poor adherence to the diuretic due to medication cost and transportation issues.",
     "Social work consulted; enrolled in a manufacturer/pharmacy medication assistance program and "
     "arranged mail-order delivery to address cost and transportation barriers."),
    ("Ran out of furosemide approximately two weeks prior to admission and did not refill the prescription.",
     "Pharmacy refill synchronization arranged with a 90-day supply."),
    ("Non-adherent with home medications over the past month; ran out of furosemide.",
     "Medication reconciliation and teach-back adherence counseling completed; weekly pill organizer provided."),
    ("Stopped taking furosemide after feeling dizzy; did not inform {pos} physician.",
     "Orthostatic vitals negative prior to discharge; counseled to call the clinic rather than stop diuretics."),
    ("Dietary indiscretion with high sodium intake over the past week, including canned soups and restaurant meals.",
     "Dietitian consult completed; 2 g sodium diet education with teach-back."),
    ("Admits to poor dietary sodium restriction over the holidays.",
     "Dietitian consult completed; 2 g sodium diet education with teach-back."),
    ("{Family} reports increased salt intake recently, including processed and frozen foods.",
     "Dietitian consult completed with patient and family; low-sodium meal planning reviewed."),
    ("Has been taking ibuprofen 400 mg two to three times daily for knee pain over the past two weeks.",
     "NSAIDs discontinued and patient counseled to avoid all NSAIDs; acetaminophen up to 3 g/day for knee pain."),
]
COMPLAINTS = ["worsening dyspnea", "shortness of breath", "can't breathe lying down",
              "leg swelling and weight gain", "dyspnea on exertion"]
EXTRA_COMORBIDITIES = [("dyslipidemia", 0.4), ("anemia", 0.2), ("COPD", 0.15), ("OSA", 0.1),
                       ("gout", 0.12), ("PAD", 0.12), ("prior stroke", 0.1)]
ALLERGIES = [("NKDA", 0.75), ("penicillin (rash)", 0.12), ("codeine (nausea)", 0.08), ("sulfa antibiotics (hives)", 0.05)]


# ---------------------------------------------------------------------------
# Clinical helpers
# ---------------------------------------------------------------------------

def egfr(cr: float, age: int, sex: str) -> int:
    """CKD-EPI 2021 creatinine equation (race-free), mL/min/1.73m2."""
    k, a = (0.7, -0.241) if sex == "F" else (0.9, -0.302)
    value = 142 * min(cr / k, 1) ** a * max(cr / k, 1) ** -1.200 * 0.9938 ** age
    return round(value * (1.012 if sex == "F" else 1))


def ckd_stage(gfr: int) -> str | None:
    if gfr < 15:
        return "CKD 5"
    if gfr < 30:
        return "CKD 4"
    if gfr < 45:
        return "CKD 3b"
    if gfr < 60:
        return "CKD 3a"
    return None


def metformin_for(gfr: int) -> str | None:
    if gfr >= 45:
        return "metformin 1000 mg BID"
    if gfr >= 30:
        return "metformin 500 mg BID"
    return None


def apixaban_for(age: int, weight: float, cr: float) -> str:
    criteria = (age >= 80) + (weight <= 60) + (cr >= 1.5)
    return "apixaban 2.5 mg BID" if criteria >= 2 else "apixaban 5 mg BID"


def spironolactone_for(gfr: int) -> str:
    return "spironolactone 25 mg daily" if gfr >= 50 else "spironolactone 12.5 mg daily"


def daily_doses(meds: list[str]) -> dict[str, float]:
    doses = {}
    for med in meds:
        m = re.match(r"([a-z]+)(?: [a-z]+)? (\d+(?:\.\d+)?) mg (\w+)", med.lower())
        if m:
            doses[m.group(1)] = float(m.group(2)) * FREQ_PER_DAY.get(m.group(3), 1)
    return doses


def drug(med: str) -> str:
    return med.split()[0].lower()


def has(meds: list[str], *names: str) -> bool:
    return any(drug(m) in names for m in meds)


def replace_med(meds: list[str], name: str, new: str | None) -> list[str]:
    out = [new if drug(m) == name else m for m in meds]
    return [m for m in out if m]


def is_reduced(hf: str) -> bool:
    return hf.startswith("HFrEF")


def fmt(x: float) -> str:
    return f"{x:.1f}"


# ---------------------------------------------------------------------------
# Patient construction
# ---------------------------------------------------------------------------

def age_at(dob: date, when: date) -> int:
    return when.year - dob.year - ((when.month, when.day) < (dob.month, dob.day))


def correct_comorbidities(p: dict, log) -> list[str]:
    items = [c.strip() for c in p["Comorbidities"].split(",")]
    original = list(items)
    items = [c for c in items if not c.startswith("CKD")]
    stage = ckd_stage(p["eGFR_baseline"])
    if stage:
        items.append(stage)
    if p["BMI"] >= 30 and "obesity" not in items:
        items.append("obesity")
    if p["BMI"] < 30 and "obesity" in items:
        items.remove("obesity")
    if p["HF_Type"] == "HFrEF (ischemic)" and "CAD" not in items:
        items.append("CAD")
    if p["HF_Type"] == "HFrEF (non-ischemic)":
        items = [c for c in items if c not in ("CAD", "prior MI")]
    if items != original:
        log("Comorbidities", ", ".join(original), ", ".join(items),
            f"CKD stage from eGFR {p['eGFR_baseline']} (CKD-EPI 2021); obesity only if BMI >= 30; "
            f"ischemic cardiomyopathy implies CAD; no CAD/MI in non-ischemic cardiomyopathy")
    return items


def correct_home_meds(p: dict, log) -> list[str]:
    meds = [m.strip() for m in p["Home_Meds"].split(";")]
    original = list(meds)
    reasons = []
    met = metformin_for(p["eGFR_baseline"])
    if has(meds, "metformin") and met not in meds:
        if met:
            meds = replace_med(meds, "metformin", met)
        else:
            meds = replace_med(meds, "metformin", "linagliptin 5 mg daily")
        reasons.append(f"metformin adjusted for eGFR {p['eGFR_baseline']}")
    if has(meds, "apixaban"):
        right = apixaban_for(p["Age"], p["Weight_kg"], p["Creatinine_baseline"])
        if right not in meds:
            meds = replace_med(meds, "apixaban", right)
            reasons.append("apixaban dose per age/weight/creatinine criteria")
        if has(meds, "aspirin"):
            meds = replace_med(meds, "aspirin", None)
            reasons.append("aspirin stopped: anticoagulant monotherapy (no recent ACS/PCI)")
    if has(meds, "aspirin") and not set(p["_comorbid"]) & ASCVD and p["Age"] >= 70:
        meds = replace_med(meds, "aspirin", None)
        reasons.append("aspirin stopped: primary prevention not recommended at age >= 70 (bleeding risk; ADA/ACC)")
    if meds != original:
        log("Home_Meds", "; ".join(original), "; ".join(meds), "; ".join(reasons))
    return meds


def new_home_meds(p: dict, rng: random.Random) -> list[str]:
    c = set(p["_comorbid"])
    meds = [rng.choice(["furosemide 20 mg daily", "furosemide 40 mg daily", "furosemide 40 mg BID"])]
    meds.append("atorvastatin 80 mg nightly" if c & ASCVD else "atorvastatin 40 mg nightly")
    if c & ASCVD and "atrial fibrillation" not in c:
        meds.append("aspirin 81 mg daily")
    met = metformin_for(p["eGFR_baseline"])
    meds.append(met or "linagliptin 5 mg daily")
    if is_reduced(p["HF_Type"]) or p["HF_Type"] == "HFmrEF":
        meds.append("metoprolol succinate 50 mg daily" if "COPD" in c else "carvedilol 12.5 mg BID")
    elif "atrial fibrillation" in c or c & {"CAD", "prior MI"}:
        meds.append("metoprolol succinate 50 mg daily")
    k_ok = p["Potassium_mEq_L"] < 5.5
    if is_reduced(p["HF_Type"]):
        meds.append(rng.choice(["losartan 50 mg daily", "lisinopril 10 mg daily", "sacubitril-valsartan 24-26 mg BID"]))
        if p["eGFR_baseline"] >= 30 and k_ok and rng.random() < 0.4:
            meds.append(spironolactone_for(p["eGFR_baseline"]))
    else:
        meds.append(rng.choice(["losartan 50 mg daily", "lisinopril 20 mg daily", "amlodipine 10 mg daily"]))
    if "atrial fibrillation" in c:
        meds.append(apixaban_for(p["Age"], p["Weight_kg"], p["Creatinine_baseline"]))
    if "gout" in c:
        meds.append("allopurinol 100 mg daily")
    if "COPD" in c:
        meds.append("tiotropium 18 mcg inhaled daily")
        meds.append("albuterol 90 mcg inhaler 2 puffs q4h PRN")
    if "anemia" in c and rng.random() < 0.3:
        meds.append("ferrous sulfate 325 mg every other day")
    return meds


# Real-world HF hospitalisation mix that new patients are drawn toward (ADHERE / GWTG-HF, approximate).
TARGET_MIX = {"hf": {"HFpEF": 0.42, "HFmrEF": 0.14, "HFrEF (ischemic)": 0.24, "HFrEF (non-ischemic)": 0.20},
              "af": 0.33, "ckd": 0.60, "age_mean": 72, "sbp_mean": 143}
LOS_WEIGHTS = {3: 28, 4: 30, 5: 22, 6: 12, 7: 8}  # median ~4 days


def plan_new_mix(sample: list[dict], n_new: int, rng: random.Random) -> list[dict]:
    """Per-patient attributes for new patients so the whole cohort moves toward TARGET_MIX.

    The original sample is kept as recorded; new patients fill the gaps (greedy deficit filling)."""
    n_s = len(sample)
    hf_count = Counter(p["HF_Type"] for p in sample)
    af_n = sum("atrial fibrillation" in p["_comorbid"] for p in sample)
    ckd_n = sum(p["eGFR_baseline"] < 60 for p in sample)
    total = n_s + n_new
    age_mean = min(80, max(66, (TARGET_MIX["age_mean"] * total - sum(p["Age"] for p in sample)) / max(n_new, 1)))
    sbp_mean = min(150, max(125, (TARGET_MIX["sbp_mean"] * total
                                  - sum(int(p["BP_mmHg"].split("/")[0]) for p in sample)) / max(n_new, 1)))
    out = []
    for j in range(n_new):
        n_now = n_s + j + 1
        hf = max(TARGET_MIX["hf"], key=lambda k: TARGET_MIX["hf"][k] * n_now - hf_count[k])
        hf_count[hf] += 1
        af = TARGET_MIX["af"] * n_now - af_n > 0.5
        af_n += af
        ckd = TARGET_MIX["ckd"] * n_now - ckd_n > 0.5
        ckd_n += ckd
        out.append({"hf": hf, "af": af, "ckd": ckd})
    rng.shuffle(out)
    afs = [o["af"] for o in out]
    rng.shuffle(afs)  # AF independent of HF type order
    for o, a in zip(out, afs):
        o.update(af=a, age_mean=age_mean, sbp_mean=sbp_mean)
    return out


def new_patient(i: int, rng: random.Random, used_mrns: set[int], mix: dict) -> dict:
    sex = rng.choice(["M", "F"])
    mrn = rng.randint(1_000_000, 9_999_999)
    while mrn in used_mrns:
        mrn = rng.randint(1_000_000, 9_999_999)
    used_mrns.add(mrn)
    admit = date(2015, 3, 1) + timedelta(days=rng.randint(0, (date(2022, 11, 30) - date(2015, 3, 1)).days))
    age_target = int(min(92, max(50, round(rng.gauss(mix["age_mean"], 7)))))
    dob = admit - timedelta(days=age_target * 365 + rng.randint(10, 355) + age_target // 4)
    age = age_at(dob, admit)
    hf = mix["hf"]
    ef = {"HFrEF (ischemic)": (20, 38), "HFrEF (non-ischemic)": (18, 38), "HFmrEF": (41, 49), "HFpEF": (50, 65)}[hf]
    height = rng.uniform(1.64, 1.86) if sex == "M" else rng.uniform(1.52, 1.72)
    weight = rng.randint(62, 128)
    for _ in range(500):  # creatinine consistent with the planned CKD status (eGFR 15-59 vs >= 60)
        cr = round(rng.uniform(0.6, 2.8), 1)
        g = egfr(cr, age, sex)
        if (g < 60) == mix["ckd"] and g >= 15:
            break
    k = round(rng.uniform(3.6, 5.6), 1)
    af = mix["af"]
    hr = rng.randint(72, 100) if af else rng.randint(70, 110)
    sbp = int(min(185, max(105, round(rng.gauss(mix["sbp_mean"], 13)))))
    dbp = int(min(105, max(58, round(sbp * 0.56 + rng.uniform(-8, 8)))))
    p = {
        "Patient_ID": f"PT-{i:04d}", "MRN": mrn,
        "Name": f"{rng.choice(LAST_NAMES)}, {rng.choice(FIRST_NAMES[sex])}",
        "DOB": dob.isoformat(), "Age": age, "Sex": sex, "HF_Type": hf, "EF_pct": rng.randint(*ef),
        "BP_mmHg": f"{sbp}/{dbp}", "HR_bpm": hr, "RR_bpm": rng.randint(18, 28),
        "SpO2": rng.choice(["91% on 2 L NC", "92% on 2 L NC", "94% on 2 L NC", "95% RA", "96% RA"]),
        "Temp_F": round(rng.uniform(97.8, 99.3), 1), "Weight_kg": weight, "BMI": round(weight / height**2, 1),
        "Creatinine_baseline": cr, "Creatinine_peak": round(cr + rng.uniform(0.1, 0.6), 1),
        "BNP_pg_mL": rng.randint(500, 2000) if hf != "HFpEF" else rng.randint(300, 1100),
        "Glucose_mg_dL": rng.randint(130, 320), "HbA1c_pct": round(rng.uniform(6.9, 10.4), 1),
        "Potassium_mEq_L": k, "LOS_days": rng.choices(list(LOS_WEIGHTS), list(LOS_WEIGHTS.values()))[0],
        "Admit_Date": admit.isoformat(),
        "IV_Loop_Diuretic": None,  # set after home furosemide is known
        "Outpatient_within_12mo": "Yes", "ESRD_Dialysis": "No", "LVAD_OHT": "No",
        "IV_loop_doses_geq2": "Yes", "LOS_geq_24h": "Yes", "Baseline_renal_function": "Yes", "Final_Cohort": "Yes",
    }
    p["eGFR_baseline"] = egfr(cr, age, sex)
    c = ["T2DM", "HTN"]
    if hf == "HFrEF (ischemic)":
        c += ["CAD"] + (["prior MI"] if rng.random() < 0.6 else [])
    elif hf != "HFrEF (non-ischemic)" and rng.random() < 0.2:
        c.append("CAD")
    if p["BMI"] >= 30:
        c.append("obesity")
    if ckd_stage(p["eGFR_baseline"]):
        c.append(ckd_stage(p["eGFR_baseline"]))
    if af:
        c.append("atrial fibrillation")
    c += [name for name, prob in EXTRA_COMORBIDITIES if rng.random() < prob]
    p["_comorbid"] = c
    p["Comorbidities"] = ", ".join(c)
    meds = new_home_meds(p, rng)
    p["_home"] = meds
    p["Home_Meds"] = "; ".join(meds)
    # IV dose about 2-2.5x the total daily oral home dose (DOSE trial), divided q12h.
    home_daily = daily_doses(meds)["furosemide"]
    iv_each = min(120, max(40, int(round(home_daily * rng.uniform(2.0, 2.5) / 2 / 20) * 20)))
    p["IV_Loop_Diuretic"] = f"furosemide {iv_each} mg IV q12h"
    p["_complaint"] = rng.choice(COMPLAINTS)
    choices = list(range(len(PRECIPITANTS)))
    p["_precip"] = rng.choice(choices)
    p["_dm_year"] = admit.year - rng.randint(4, 22)
    p["Source"] = "New"
    return p


def load_sample(log_rows: list[dict]) -> list[dict]:
    xl = pd.read_excel(SAMPLE, sheet_name=None)
    notes = xl["Encounters_Notes"]
    patients = []
    for row in xl["Patients"].to_dict("records"):
        pid = row["Patient_ID"]

        def log(field, old, new, reason, _pid=pid):
            log_rows.append({"Patient_ID": _pid, "Field": field, "Original": old, "Corrected": new, "Reason": reason})

        p = dict(row)
        admit, dob = date.fromisoformat(str(p["Admit_Date"])[:10]), date.fromisoformat(str(p["DOB"])[:10])
        p["Admit_Date"], p["DOB"] = admit.isoformat(), dob.isoformat()
        true_age = age_at(dob, admit)
        if true_age != p["Age"]:
            log("Age", p["Age"], true_age, "age recalculated from DOB at the admission date")
            p["Age"] = true_age
        last, first = [s.strip() for s in p["Name"].split(",")]
        if first.title() in NAME_SEX and NAME_SEX[first.title()] != p["Sex"]:
            pool = FIRST_NAMES[p["Sex"]]
            new_first = pool[int(pid.split("-")[1]) * 7 % len(pool)]
            log("Name", p["Name"], f"{last}, {new_first}",
                f"first name is typically {'female' if p['Sex'] == 'M' else 'male'} but Sex is {p['Sex']}; "
                f"name changed (sex kept because eGFR and dosing depend on it)")
            p["Name"] = f"{last}, {new_first}"
        p["eGFR_baseline"] = egfr(p["Creatinine_baseline"], p["Age"], p["Sex"])
        p["_comorbid"] = correct_comorbidities(p, log)
        p["Comorbidities"] = ", ".join(p["_comorbid"])
        p["_home"] = correct_home_meds(p, log)
        p["Home_Meds"] = "; ".join(p["_home"])

        pn = notes[notes.Patient_ID == pid]
        hp = pn[pn.Note_Type == "Admission H&P"].Note_Text.iloc[0]
        ed = pn[pn.Note_Type == "ED Note"].Note_Text.iloc[0]
        cc = re.search(r'Chief Complaint: "(.*?)\."', hp)
        p["_complaint"] = cc.group(1) if cc else "worsening dyspnea"
        yr = re.search(r"T2DM \(diagnosed (\d{4})\)", hp)
        p["_dm_year"] = int(yr.group(1)) if yr else admit.year - 10
        keys = ["medication cost and transportation", "two weeks prior to admission", "Non-adherent with home",
                "after feeling dizzy", "canned soups", "over the holidays", "processed and frozen foods", "ibuprofen"]
        p["_precip"] = next((i for i, key in enumerate(keys) if key in ed), 4)
        p["Source"] = "Original sample"
        patients.append(p)
    return patients


# ---------------------------------------------------------------------------
# Hospital course and discharge plan
# ---------------------------------------------------------------------------

def iv_doses_per_day(regimen: str) -> int:
    return {"q8h": 3, "q12h": 2, "q6h": 4}.get(regimen.split()[-1], 2)


def hospital_course(p: dict, rng: random.Random) -> list[dict]:
    """One dict per hospital day (day 1 = admission) plus the discharge morning."""
    los = p["LOS_days"]
    admit = date.fromisoformat(p["Admit_Date"])
    sbp, dbp = map(int, p["BP_mmHg"].split("/"))
    on_o2 = "NC" in p["SpO2"]
    peak_day = min(max(2, (los + 1) // 2 + 1), los)
    base, peak = p["Creatinine_baseline"], p["Creatinine_peak"]
    dc_cr = round(base + rng.choice([0.0, 0.1, 0.1, 0.2]) * (peak > base + 0.1), 1)
    dc_cr = min(dc_cr, peak)
    days, weight, k = [], float(p["Weight_kg"]), p["Potassium_mEq_L"]
    kcl_given, mg_given = 0.0, False
    # Total IV-phase fluid removal ~0.4-0.9 L/day, 1.5-6 L in total (real-world median in-hospital
    # weight loss is ~2-4 kg; ADHERE / DOSE).
    iv_days = los - 1
    target = rng.uniform(max(1.5, 0.4 * iv_days), max(2.0, min(6.0, 0.9 * iv_days)))
    shares = [rng.uniform(0.8, 1.2) for _ in range(iv_days)]
    iv_nets = [round(target * s / sum(shares), 1) for s in shares]
    for d in range(1, los + 2):
        iv = d < los  # IV on days 1..LOS-1, oral trial on day LOS, discharge day LOS+1
        if d == 1:
            cr = base
        elif d <= peak_day:
            cr = round(base + (peak - base) * (d - 1) / (peak_day - 1), 1)
        else:
            frac = (d - peak_day) / (los + 1 - peak_day)
            cr = round(peak + (dc_cr - peak) * frac, 1)
        net = iv_nets[d - 1] if iv else round(rng.uniform(0.2, 0.5), 1)
        if d == los + 1:
            net = 0.0
        k_event = mg_event = None
        if d > 1:
            k = round(k - (rng.uniform(0.1, 0.3) if days[-1]["iv"] else rng.uniform(-0.1, 0.1)), 1)
            k = round(k + kcl_given, 1)
            kcl_given = 0.0
        k = max(k, 3.4)
        if k < 4.0 and d <= los:
            k_event = ("Potassium chloride 40 mEq PO x2 given" if k < 3.5 else "Potassium chloride 40 mEq PO given")
            kcl_given = 0.6 if k < 3.5 else 0.4
        mg = round(rng.uniform(2.0, 2.3), 1) if mg_given else round(rng.uniform(1.8, 2.3), 1)
        mg_given = mg < 2.0 and d <= los
        if mg_given:
            mg_event = "Magnesium sulfate 2 g IV given"
        frac_day = min(d - 1, 3) / 3
        days.append({
            "day": d, "date": admit + timedelta(days=d - 1), "iv": iv, "net_L": net,
            "weight": round(weight, 1), "cr": cr, "k": k,
            "na": rng.randint(133, 140), "mg": mg,
            "sbp": int(sbp - (sbp - rng.randint(118, 136)) * frac_day),
            "dbp": int(dbp - (dbp - rng.randint(68, 80)) * frac_day),
            "hr": int(p["HR_bpm"] - (p["HR_bpm"] - rng.randint(68, 84)) * frac_day),
            "spo2": p["SpO2"] if d == 1 else ("94% on 1 L NC" if on_o2 and d == 2 else f"{rng.randint(94, 97)}% RA"),
            "glucose": (rng.randint(140, 175), rng.randint(178, 230)),
            "k_event": k_event, "mg_event": mg_event,
        })
        weight -= net + rng.uniform(-0.15, 0.15)
    days[-1]["k"] = round(max(days[-1]["k"], 3.6), 1)
    return days


def discharge_plan(p: dict, course: list[dict], rng: random.Random) -> dict:
    home = list(p["_home"])
    dc = course[-1]
    gfr_dc = egfr(dc["cr"], p["Age"], p["Sex"])
    k_dc, sbp_dc = dc["k"], dc["sbp"]
    c = set(p["_comorbid"])
    meds, changes, deferred = [], [], []
    held_k = p["Potassium_mEq_L"] >= 5.5

    for m in home:
        name = drug(m)
        if name == "furosemide":
            home_daily = daily_doses([m])["furosemide"]
            if gfr_dc < 45 or p["BNP_pg_mL"] > 1500:
                # Double the home daily dose (max 160 mg/day) after a decompensation.
                new = {20: "furosemide 40 mg daily", 40: "furosemide 40 mg BID",
                       80: "furosemide 80 mg BID"}.get(int(home_daily), "furosemide 80 mg BID")
            else:
                new = m
            if new != m:
                changes.append(f"CHANGED: {m} -> {new} (higher maintenance dose after decompensation)")
            meds.append(new)
        elif name == "metformin" or name == "linagliptin":
            met = metformin_for(gfr_dc)
            if name == "metformin" and met is None:
                changes.append(f"STOPPED: {m} (discharge eGFR {gfr_dc} < 30); linagliptin 5 mg daily started")
                meds.append("linagliptin 5 mg daily")
            elif name == "metformin" and met != m:
                changes.append(f"CHANGED: {m} -> {met} (discharge eGFR {gfr_dc})")
                meds.append(met)
            else:
                meds.append(m)
        elif name == "spironolactone" and (gfr_dc < 30 or k_dc > 5.0):
            changes.append(f"HELD: {m} (discharge eGFR {gfr_dc}, K {k_dc}; MRA requires eGFR >= 30 and K <= 5.0)")
        elif name == "spironolactone" and m == "spironolactone 12.5 mg daily" and 5.0 < p["Potassium_mEq_L"] < 5.5:
            changes.append(f"HELD: {m} (admission K {p['Potassium_mEq_L']} on the lowest dose; resume if BMP in "
                           f"1 week shows K < 5.0)")
        elif name == "spironolactone" and m != "spironolactone 12.5 mg daily" and \
                (gfr_dc < 50 or p["Potassium_mEq_L"] > 5.0):
            # Label: 25 mg every other day (12.5 mg daily) if eGFR 30-50; halve the dose for K 5.0-5.5.
            why = (f"admission K {p['Potassium_mEq_L']}" if p["Potassium_mEq_L"] > 5.0 else f"discharge eGFR {gfr_dc}")
            changes.append(f"CHANGED: {m} -> spironolactone 12.5 mg daily (dose reduced for {why})")
            meds.append("spironolactone 12.5 mg daily")
        elif name in ("losartan", "lisinopril", "sacubitril-valsartan", "spironolactone"):
            if held_k and k_dc > 5.0:
                changes.append(f"HELD: {m} (admission K {p['Potassium_mEq_L']}, discharge K {k_dc}); "
                               f"resume per BMP in 3 days")
            else:
                if held_k:
                    changes.append(f"RESUMED: {m} (held for admission K {p['Potassium_mEq_L']}; discharge K {k_dc})")
                meds.append(m)
        elif name == "ferrous" and "anemia" in c and not p["_iron_deficient"]:
            changes.append(f"STOPPED: {m} (iron studies show replete iron stores)")
        elif name == "amlodipine" and is_reduced(p["HF_Type"]):
            changes.append(f"STOPPED: {m} (no HF benefit; BP room used for GDMT)")
        elif name == "apixaban":
            right = apixaban_for(p["Age"], dc["weight"], dc["cr"])
            if right != m:
                changes.append(f"CHANGED: {m} -> {right} (dose-reduction criteria)")
            meds.append(right)
        else:
            meds.append(m)

    if is_reduced(p["HF_Type"]):
        if not has(meds, "carvedilol", "metoprolol"):
            bb = "metoprolol succinate 25 mg daily" if "COPD" in c else "carvedilol 3.125 mg BID"
            meds.append(bb)
            changes.append(f"NEW: {bb} (evidence-based beta-blocker for HFrEF)")
        if not has(meds, "losartan", "lisinopril", "sacubitril-valsartan") and not (held_k and k_dc > 5.0):
            if k_dc <= 5.0 and gfr_dc >= 30 and sbp_dc >= 100:
                meds.append("losartan 25 mg daily")
                changes.append("NEW: losartan 25 mg daily (RAAS inhibition for HFrEF)")
            else:
                deferred.append(f"RAAS inhibitor deferred to clinic (discharge K {k_dc}, eGFR {gfr_dc}, SBP {sbp_dc})")
        started_raas = any(ch.startswith("NEW: losartan") for ch in changes)
        if not has(meds, "spironolactone") and not any(ch.startswith("HELD: spironolactone") for ch in changes):
            if started_raas and gfr_dc < 45:
                deferred.append(f"MRA deferred to clinic: started losartan today with eGFR {gfr_dc}; add "
                                f"spironolactone after BMP in 1 week (sequential initiation in CKD)")
            elif gfr_dc >= 30 and k_dc < 5.0 and rng.random() < 0.6:
                deferred.append(f"MRA deferred to the first heart failure clinic visit to recheck potassium and "
                                f"creatinine after diuresis (one new drug class at a time; discharge K {k_dc}, "
                                f"eGFR {gfr_dc})")
            elif gfr_dc >= 30 and k_dc < 5.0:
                spiro = spironolactone_for(gfr_dc)
                meds.append(spiro)
                changes.append(f"NEW: {spiro} (MRA for HFrEF; eGFR {gfr_dc}, K {k_dc})")
            else:
                deferred.append(f"MRA not started (eGFR {gfr_dc}, K {k_dc}; initiation requires eGFR >= 30 and K < 5.0)")
    if not has(meds, "empagliflozin"):
        if gfr_dc >= 20 and rng.random() < 0.35:
            deferred.append("SGLT2 inhibitor deferred: insurance prior authorization pending; to start at "
                            "follow-up once approved")
        elif gfr_dc >= 20:
            meds.append("empagliflozin 10 mg daily")
            changes.append(f"NEW: empagliflozin 10 mg daily (SGLT2 inhibitor for HF and T2DM; eGFR {gfr_dc})")
        else:
            deferred.append(f"SGLT2 inhibitor not started (eGFR {gfr_dc} < 20)")
    if p["HbA1c_pct"] >= 9.0 or (p["HbA1c_pct"] >= 8.0 and gfr_dc < 30):
        meds.append("insulin glargine 10 units nightly")
        changes.append(f"NEW: insulin glargine 10 units nightly (HbA1c {p['HbA1c_pct']}%)")
    if k_dc < 4.0 and not any(ch.startswith("NEW: spironolactone") for ch in changes):
        meds.append("potassium chloride 20 mEq daily x7 days")
        changes.append(f"NEW: potassium chloride 20 mEq daily x7 days (discharge K {k_dc})")
    if p["_precip"] == 7:
        changes.append("STOPPED: ibuprofen (NSAID; worsens HF and renal function)")
    iron_iv = "anemia" in c and p["EF_pct"] <= 49 and p["_iron_deficient"]
    if iron_iv:
        changes.append("GIVEN: ferric carboxymaltose 750 mg IV x1 prior to discharge (iron deficiency in HF)")
    if "anemia" in c and p["_iron_deficient"] and p["EF_pct"] >= 50 and not has(meds, "ferrous"):
        meds.append("ferrous sulfate 325 mg every other day")
        changes.append("NEW: ferrous sulfate 325 mg every other day (iron deficiency with preserved EF)")
    return {"meds": meds, "changes": changes, "deferred": deferred, "egfr": gfr_dc, "k": k_dc,
            "cr": dc["cr"], "weight": dc["weight"], "date": dc["date"], "iron_iv": iron_iv}


# ---------------------------------------------------------------------------
# Note rendering (unstructured prose)
# ---------------------------------------------------------------------------
# Every note is free text. Wording varies, and a random subset of notes gets extra
# details. Optional details are conditioned on the patient's own facts (CPAP only
# with OSA, AF telemetry only with AF, ...). Each note opens with an informal
# identifier line (name, MRN, patient ID, encounter) added in main().

def pronouns(p):
    return ("he", "his", "him") if p["Sex"] == "M" else ("she", "her", "her")


def who(p):
    last, first = [s.strip() for s in p["Name"].split(",")]
    last = last.title()
    m = p["Sex"] == "M"
    return {"first": first, "last": last, "full": f"{first} {last}", "ref": f"{'Mr.' if m else 'Ms.'} {last}",
            "he": "he" if m else "she", "He": "He" if m else "She", "his": "his" if m else "her",
            "His": "His" if m else "Her", "him": "him" if m else "her", "man": "man" if m else "woman"}


def sprinkle(rng, pool, chance=0.5, most=2):
    """With probability `chance`, return 1..`most` of the applicable extra sentences."""
    pool = [s for s in pool if s]
    if not pool or rng.random() > chance:
        return ""
    return " " + " ".join(rng.sample(pool, rng.randint(1, min(most, len(pool)))))


def med_list(meds):
    return "; ".join(meds)


def rhythm(p, hr):
    if "atrial fibrillation" in p["_comorbid"]:
        return f"atrial fibrillation with a ventricular rate of {hr}"
    return f"sinus tachycardia at {hr}" if hr > 100 else f"sinus rhythm at {hr}"


def make_echo(p, rng):
    """Per-patient echo measurements (kept the same in every note that quotes the echo)."""
    hfpef = p["HF_Type"] == "HFpEF"
    return {
        # Every echo template describes a dilated LA and/or grade II diastolic dysfunction, so (ASE 2016)
        # LAVI must be > 34 mL/m2 and average E/e' > 14.
        "lavi": rng.randint(36, 54) if hfpef else rng.randint(35, 48),
        "ee": rng.randint(15, 22) if hfpef else rng.randint(15, 19),
        "rvsp": rng.randint(32, 58), "lvidd": round(rng.uniform(5.8, 7.1), 1),
        "ivs": round(rng.uniform(1.2, 1.5), 1),
        "mr": rng.choice(["mild", "mild to moderate", "moderate"]),
        "wall": rng.choice(["inferior and inferolateral akinesis", "anterior and apical akinesis",
                            "anteroseptal hypokinesis with an akinetic apex"]),
    }


def echo_text(p):
    ef, e = p["EF_pct"], p["_echo"]
    if p["HF_Type"] == "HFrEF (ischemic)":
        return (f"an LVEF of {ef}% with {e['wall']}, {e['mr']} functional MR, a dilated LA (LAVI {e['lavi']} mL/m2) "
                f"and an estimated RVSP of {e['rvsp']} mmHg")
    if p["HF_Type"] == "HFrEF (non-ischemic)":
        return (f"an LVEF of {ef}% with a dilated LV (LVIDd {e['lvidd']} cm), global hypokinesis and {e['mr']} "
                f"functional MR")
    if p["HF_Type"] == "HFmrEF":
        return (f"an LVEF of {ef}% with mild global hypokinesis and grade II diastolic dysfunction (E/e' {e['ee']}, "
                f"LAVI {e['lavi']} mL/m2)")
    return (f"an LVEF of {ef}% with concentric LVH (septum {e['ivs']} cm), grade II diastolic dysfunction "
            f"(E/e' {e['ee']}), an enlarged LA (LAVI {e['lavi']} mL/m2) and an estimated RVSP of {e['rvsp']} mmHg")


def hgb_for(p, rng):
    anemia = "anemia" in p["_comorbid"]
    if p["Sex"] == "F":
        return round(rng.uniform(9.4, 11.4) if anemia else rng.uniform(12.2, 14.2), 1)
    return round(rng.uniform(9.8, 12.4) if anemia else rng.uniform(13.4, 15.6), 1)


def social(p, rng, w):
    c = p["_comorbid"]
    smoke = ("former smoker, 30 pack-years, quit 8 years ago" if "COPD" in c
             else rng.choice(["never smoker", "never smoker", "former smoker, quit over 20 years ago"]))
    living = rng.choice([f"lives with {w['his']} spouse", "lives alone", f"lives with {w['his']} daughter"])
    alcohol = rng.choice(["drinks rarely", "does not drink", "has one or two drinks a week"])
    work = rng.choice([" and is retired", ", a retired teacher", " and works part-time as a cashier",
                       ", a retired truck driver", ""])
    smoke_prose = {"never smoker": "has never smoked",
                   "former smoker, quit over 20 years ago": "quit smoking more than 20 years ago",
                   "former smoker, 30 pack-years, quit 8 years ago": "is a former smoker with 30 pack-years who quit 8 years ago"}[smoke]
    return smoke, (f"{w['He']} {smoke_prose}, {alcohol}, and does not use drugs. {w['He']} {living}{work}, and is "
                   f"independent in daily activities.")


def a1c_goal(age):
    return 8.0 if age >= 75 else 7.0


def allergy_prose(p, w):
    if p["Allergies"] == "NKDA":
        return "No known drug allergies."
    extra = " but has tolerated furosemide, a non-antibiotic sulfonamide, for years" if "sulfa" in p["Allergies"] else ""
    return f"{w['He']} is allergic to {p['Allergies']}{extra}."


def heart_prose(p):
    rhythm_word = "irregularly irregular" if "atrial fibrillation" in p["_comorbid"] else "regular"
    sounds = ("with an S3 gallop and a holosystolic murmur at the apex" if is_reduced(p["HF_Type"])
              else "with an S4 and no murmur")
    return f"the heart rhythm was {rhythm_word} {sounds}"


def change_prose(ch, w):
    """'NEW: x (why)' -> 'We started x (why).'"""
    kind, rest = ch.split(": ", 1)
    verb = {"NEW": "We started", "CHANGED": "We changed", "STOPPED": "We stopped", "HELD": "We held",
            "RESUMED": "We resumed", "GIVEN": f"{w['He']} received"}[kind]
    return f"{verb} {rest.replace(' -> ', ' to ')}."


def ed_note(p, d1, bits, rng):
    w = bits["w"]
    sbp = int(p["BP_mmHg"].split("/")[0])
    arrival = rng.choice(["presents via EMS with", "was brought in by EMS for", "came to the ED with about a week of"])
    extras = sprinkle(rng, [
        "EMS gave sublingual nitroglycerin 0.4 mg once en route for the high blood pressure." if sbp >= 160 else None,
        "Bedside ultrasound showed diffuse bilateral B-lines and a plethoric IVC without respiratory variation.",
        f"{w['He']} is afebrile without infectious symptoms, so blood cultures were not sent.",
        f"{w['He']} voided about {rng.randint(6, 12) * 100} mL in the first 2 hours after the diuretic.",
        "The medication list was confirmed against the pharmacy fill history.",
    ], chance=0.55)
    return (
        f"{w['ref']} is a {p['Age']}-year-old {w['man']} with {p['HF_Type']} (EF {p['EF_pct']}%), T2DM, {bits['hx']} who "
        f"{arrival} {p['_complaint']}. {bits['precip']} On arrival {w['he']} had a temperature of {p['Temp_F']}, "
        f"heart rate {p['HR_bpm']}, blood pressure {p['BP_mmHg']} and respiratory rate {p['RR_bpm']}, saturating "
        f"{p['SpO2']}. JVP was elevated to about {bits['jvp']} cm with bibasilar crackles, {heart_prose(p)}, and "
        f"{bits['edema']} pitting edema to the {bits['edema_level']}. ECG showed {rhythm(p, p['HR_bpm'])} without acute "
        f"ST changes. Labs were notable for BNP {p['BNP_pg_mL']}, creatinine {fmt(d1['cr'])} (baseline "
        f"{fmt(p['Creatinine_baseline'])}), potassium {d1['k']}, sodium {d1['na']}, glucose {p['Glucose_mg_dL']} and "
        f"hs-troponin I {bits['trop1']} ng/L. Chest x-ray showed pulmonary vascular congestion{bits['effusion']}. "
        f"{w['He']} was given {re.sub(r' q[0-9]+h$', '', p['IV_Loop_Diuretic'])} once with brisk urine output"
        f"{' and placed on supplemental oxygen' if 'NC' in p['SpO2'] else ''}.{extras} "
        f"{rng.choice(['Admitted to hospital medicine on telemetry.', 'Hospital medicine will admit to telemetry.', 'Plan is admission to a telemetry bed under hospital medicine.'])}"
    )


def hp_note(p, d1, bits, rng):
    w = bits["w"]
    c = p["_comorbid"]
    home = p["_home"]
    sbp = int(p["BP_mmHg"].split("/")[0])
    dvt = ("is already on therapeutic apixaban" if has(home, "apixaban")
           else "with heparin 5,000 units SC q8h" if p["eGFR_baseline"] < 30 else "with enoxaparin 40 mg SC daily")
    basal = round(p["Weight_kg"] * (0.1 if (p["eGFR_baseline"] < 45 or p["Age"] >= 70) else 0.15))
    k_raisers = [m.split()[0] for m in home if drug(m) in ("losartan", "lisinopril", "sacubitril-valsartan", "spironolactone")]
    if d1["k"] >= 5.5:
        k_plan = (f"Potassium is {d1['k']}, so we are holding {', '.join(k_raisers) or 'potassium-raising agents'}, "
                  f"giving a low-potassium diet and no supplements, and will recheck in the morning; there are no "
                  f"hyperkalemic ECG changes.")
    elif d1["k"] > 5.0 and has(home, "spironolactone"):
        action = ("hold it, since " + w["he"] + " is already on the lowest dose" if "spironolactone 12.5 mg daily" in home
                  else "reduce it to 12.5 mg daily")
        k_plan = (f"Potassium is {d1['k']} on spironolactone, so we will {action}, avoid potassium "
                  f"supplements and recheck in the morning; magnesium will be kept at least 2.0.")
    else:
        k_plan = f"We will replete electrolytes to keep potassium 4.0-5.0 and magnesium at least 2.0 during diuresis."
    ckd = ckd_stage(p["eGFR_baseline"])
    plan = [
        f"This is acute decompensated heart failure with {'reduced' if is_reduced(p['HF_Type']) else 'mildly reduced' if p['HF_Type'] == 'HFmrEF' else 'preserved'} "
        f"ejection fraction, warm and wet, NYHA class IV on presentation, precipitated by {bits['precip_short']}. We will "
        f"start {p['IV_Loop_Diuretic']} aiming for net negative 1-1.5 L a day, with strict intake and output, daily "
        f"standing weights, a 2 g sodium diet, 1.5 L fluid restriction, and daily BMP and magnesium."
        + (f" We will continue {w['his']} home beta-blocker since {w['he']} is warm without low-output signs."
           if has(home, "carvedilol", "metoprolol") else ""),
        f"For diabetes (HbA1c {p['HbA1c_pct']}%) we will hold {'metformin' if has(home, 'metformin') else 'oral agents'} "
        f"and use insulin glargine {basal} units nightly with lispro correction, goal glucose 140-180, under the "
        f"hypoglycemia protocol.",
        f"{w['His']} baseline creatinine is {fmt(p['Creatinine_baseline'])} (eGFR {p['eGFR_baseline']}"
        f"{', CKD stage ' + ckd.split()[1] if ckd else ''}); we will watch for worsening renal function during "
        f"decongestion and avoid nephrotoxins and contrast.",
        k_plan,
        (f"Blood pressure should improve with decongestion." if sbp >= 140 else "Blood pressure is controlled."),
    ]
    if "atrial fibrillation" in c:
        plan.append(f"Atrial fibrillation (CHA2DS2-VASc at least 3) is rate controlled at {p['HR_bpm']}; we will continue "
                    f"rate control and {next(m for m in home if drug(m) == 'apixaban')}, dose criteria reviewed.")
    if set(c) & {"CAD", "prior MI"}:
        plan.append("Troponin is flat without angina, so ACS is unlikely; we will continue the statin"
                    + ("" if has(home, "apixaban") else " and aspirin") + ".")
    if "anemia" in c:
        plan.append(f"For anemia (hemoglobin {bits['hgb']}) we will send iron studies.")
    if "COPD" in c:
        plan.append("COPD is not exacerbated; continue tiotropium with albuterol as needed.")
    if "OSA" in c:
        plan.append(f"{w['He']} will continue {w['his']} home CPAP at night.")
    if "gout" in c:
        plan.append("No gout flare; " + ("continue allopurinol." if has(home, "allopurinol") else "we will watch for a flare with diuresis."))
    plan.append(f"VTE prophylaxis {dvt}.")
    plan.append(f"{w['He']} is full code, {rng.choice(['confirmed with the patient', 'discussed with the patient and family', 'per the patient'])}. "
                + rng.choice(["Expect a stay of more than two midnights.", "PT and OT once able.",
                              "Anticipate discharge home once euvolemic on an oral diuretic."]))

    hpi_extra = sprinkle(rng, [
        f"{w['He']} has a home scale but has not been weighing daily." if rng.random() < 0.5 else f"{w['He']} does not own a home scale.",
        f"{w['He']} now gets short of breath walking about {rng.choice([20, 30, 50])} feet, where before {w['he']} could walk 2 blocks.",
        f"{w['He']} has slept in a recliner for the past 3 nights.",
        f"{w['His']} shoes and pants have been fitting tighter.",
        f"{w['He']} reports a decreased appetite and early satiety.",
    ], chance=0.6)
    fh = rng.choice(["{His} father had coronary disease and {his} mother had diabetes.",
                     "{His} mother had hypertension and diabetes, and a brother had an MI at 60.",
                     "Both parents had type 2 diabetes; family history is otherwise non-contributory.",
                     "{His} father died of heart failure and a sister has diabetes."]).format(His=w["His"], his=w["his"])
    other = sprinkle(rng, [
        f"{w['His']} health care proxy is {w['his']} {bits['family'].lower()}.",
        f"{w['He']} received the influenza vaccine this season.",
        f"{w['He']} uses a cane outdoors and has had no falls this year.",
        f"{w['He']} eats canned and fast food often and does not track sodium." if p["_precip"] in (4, 5, 6) else None,
    ], chance=0.5)
    ros = rng.choice([
        f"On review of systems {w['he']} endorses dyspnea, orthopnea, PND, leg swelling and fatigue, and denies chest pain, "
        f"fever, melena, hematochezia and urinary symptoms; the rest of the review is negative.",
        f"Review of systems is positive for exertional dyspnea, orthopnea, PND, bilateral leg swelling and fatigue; "
        f"{w['he']} denies palpitations, syncope, fever, chills, productive cough, abdominal pain, melena and urinary "
        f"symptoms.",
    ])
    general = rng.choice(["mildly dyspneic at rest but speaking full sentences", "tachypneic and sitting upright",
                          "uncomfortable and dyspneic with conversation"])
    q_waves = ", with pathologic Q waves inferiorly" if "prior MI" in c else ""
    hpi_open = rng.choice([
        f"{w['ref']} is a {p['Age']}-year-old {w['man']} with {p['HF_Type']} (EF {p['EF_pct']}% on {w['his']} most recent "
        f"echo), type 2 diabetes diagnosed in {p['_dm_year']}, {bits['hx']}, who presents with {p['_complaint']} "
        f"that has progressed over 5-7 days.",
        f"{w['ref']}, {p['Age']}, has a history of {p['HF_Type']} (EF {p['EF_pct']}%), type 2 diabetes since "
        f"{p['_dm_year']}, and {bits['hx']}, and is admitted after about a week of {p['_complaint']}.",
    ])
    return (
        f"{hpi_open} {w['He']} needs {bits['pillows']} pillows to sleep, wakes at night short of breath, and reports a "
        f"weight gain of {rng.choice(['about', 'approximately', 'roughly'])} {bits['gain']} kg. {bits['precip']}"
        f"{hpi_extra} {w['He']} denies chest pain, fever, syncope and palpitations, and was last seen in clinic within "
        f"the past 12 months.\n\n"
        f"{w['His']} history includes {p['HF_Type']}, {', '.join(c)}. At home {w['he']} takes {med_list(home)}. "
        f"{allergy_prose(p, w)} {bits['social']} {fh}{other} {ros}\n\n"
        f"On examination {w['his']} temperature was {p['Temp_F']} F, heart rate {p['HR_bpm']}, blood pressure "
        f"{p['BP_mmHg']}, respiratory rate {p['RR_bpm']}, saturating {p['SpO2']}. {w['His']} weight is {p['Weight_kg']} kg "
        f"(estimated dry weight {bits['dry']} kg) and BMI {p['BMI']}. {w['He']} appeared {general}. JVP was about "
        f"{bits['jvp']} cm H2O with positive hepatojugular reflux, {heart_prose(p)}, there were bibasilar crackles"
        f"{bits['lung_extra']}, the abdomen was soft and non-tender{rng.choice(['', ' with mild hepatomegaly'])}, "
        f"and there was {bits['edema']} pitting edema to the {bits['edema_level']} with warm extremities. "
        f"{w['He']} was alert and oriented.\n\n"
        f"Admission labs showed sodium {d1['na']}, potassium {d1['k']}, creatinine {fmt(d1['cr'])} (baseline "
        f"{fmt(p['Creatinine_baseline'])}, eGFR {p['eGFR_baseline']}), BUN {bits['bun']}, glucose {p['Glucose_mg_dL']}, "
        f"magnesium {d1['mg']}, BNP {p['BNP_pg_mL']} pg/mL, hs-troponin I {bits['trop1']} then {bits['trop2']} ng/L "
        f"(flat), hemoglobin {bits['hgb']}, WBC {bits['wbc']} and platelets {bits['plt']}; HbA1c was {p['HbA1c_pct']}% "
        f"at {w['his']} PCP visit on {bits['a1c_date']}. ECG showed {rhythm(p, p['HR_bpm'])}{q_waves}, without acute "
        f"ST-T changes. Chest x-ray showed cephalization and interstitial edema{bits['effusion']}. {w['His']} most "
        f"recent echo showed {echo_text(p)}.\n\n"
        + " ".join(plan)
    )


def progress_note(p, day, prev, total_net, rng, ctx):
    w = ctx["w"]
    early = day["day"] <= 2
    po_day = not day["iv"]
    c = p["_comorbid"]
    symptoms = rng.choice([
        f"reports {w['his']} breathing is improving but {w['he']} still needs 2 pillows",
        f"says breathing was somewhat better overnight, though {w['he']} still gets short of breath walking to the bathroom",
        "notes less leg swelling, though orthopnea persists on 2 pillows",
    ] if early else [
        f"reports {w['his']} breathing is much improved and {w['he']} slept flat",
        f"had no orthopnea overnight and walked the hallway twice without dyspnea",
        f"feels close to baseline and is asking about going home",
        f"slept flat without PND, and {w['his']} leg swelling is much better",
    ])
    edema = "2+" if early else ("1+" if day["day"] <= 4 else "trace")
    jvp = max(6, 14 - 2 * day["day"])
    lungs = "fine bibasilar crackles" if day["day"] <= 3 else "clear lungs"
    vitals = (f"temperature 98.{rng.randint(1, 8)}, heart rate {day['hr']}, blood pressure {day['sbp']}/{day['dbp']}, "
              f"respiratory rate {rng.randint(16, 20)}, saturating {day['spo2']}")
    io = rng.choice([f"{w['He']} was net negative {fmt(prev['net_L'])} L over the past 24 hours ({fmt(total_net)} L since admission)",
                     f"Intake and output were -{fmt(prev['net_L'])} L for the day and -{fmt(total_net)} L for the stay"])
    weight = rng.choice([f"weight this morning is {fmt(day['weight'])} kg, down from {p['Weight_kg']} kg on admission",
                         f"standing weight {fmt(day['weight'])} kg compared with {p['Weight_kg']} kg on admission"])
    labs = (f"sodium {day['na']}, potassium {day['k']}, creatinine {fmt(day['cr'])} and magnesium {day['mg']}, with "
            f"fingersticks {day['glucose'][0]}-{day['glucose'][1]}")
    events = []
    if ctx.get("iron_text"):
        events.append(f"Iron studies came back with {ctx.pop('iron_text')}.")
    if day["cr"] - p["Creatinine_baseline"] >= 0.3:
        events.append(f"The creatinine rise above baseline {fmt(p['Creatinine_baseline'])} is in the setting of effective "
                      f"decongestion with stable hemodynamics and is not a reason to stop diuresis; avoiding nephrotoxins.")
    if day["k_event"]:
        events.append(day["k_event"].replace("Potassium chloride", "Potassium chloride") + " for the low potassium.")
    if day["mg_event"]:
        events.append(day["mg_event"] + ".")
    diuretic = (f"IV furosemide was stopped last evening and {w['he']} is on oral {ctx['dc_furosemide']} today to "
                f"confirm a stable weight before discharge." if po_day
                else f"We will continue {p['IV_Loop_Diuretic']}.")
    dm = rng.choice(["Glucose is at goal on glargine with correctional lispro.",
                     "Sugars are running 140s to 200s on basal plus correction insulin without hypoglycemia, so no changes.",
                     "Basal-correction insulin continues with acceptable fingersticks."])
    dispo = ("Likely discharge tomorrow if the weight holds on the oral regimen." if po_day
             else rng.choice(["Continue inpatient diuresis.", f"{w['He']} is not yet euvolemic, so IV diuresis continues.",
                              "Still volume overloaded; continue the current plan."]))
    extra = sprinkle(rng, [
        ("Telemetry shows atrial fibrillation with rates in the 70s to 90s and no pauses." if "atrial fibrillation" in c
         else "Telemetry shows sinus rhythm with occasional PVCs."),
        f"PT saw {w['him']} and {w['he']} walked 150 feet independently with no PT needs at discharge." if not early else None,
        f"PT recommends home health PT after {w['he']} walked 100 feet with a rolling walker." if not early else None,
        f"{w['He']} is tolerating the 2 g sodium, consistent-carbohydrate diet.",
        f"{w['He']} used CPAP overnight." if "OSA" in c else None,
        f"{w['His']} {ctx['family'].lower()} was at the bedside and questions were answered.",
        "Social work is following for medication costs." if p["_precip"] == 0 else None,
        f"Heart failure teaching has started on daily weights, sodium and warning symptoms." if not early else None,
        f"{w['He']} had a bowel movement yesterday and is voiding without difficulty.",
    ], chance=0.5, most=2)
    style = rng.choice(["a", "b", "c"])
    if style == "a":
        return (f"{w['ref']} {symptoms}. Vitals: {vitals}. {io}, and {weight}. On exam JVP is about {jvp} cm with {lungs} "
                f"and {edema} edema. Labs this morning show {labs}. {' '.join(events)} {diuretic} {dm} {dispo}{extra}")
    if style == "b":
        return (f"Seen and examined at the bedside. {w['He']} {symptoms}.{extra} {w['He']} is afebrile with {vitals}. "
                f"{io}; {weight}. JVP about {jvp} cm, {lungs}, {edema} lower-extremity edema. This morning's labs: "
                f"{labs}. Acute decompensated heart failure, improving with diuresis. {' '.join(events)} {diuretic} "
                f"{dm} Daily BMP, magnesium, strict I/O and weights. {dispo}")
    return (f"Brief update on {w['ref']}: {w['he']} {symptoms}. {io}. {w['His']} {weight}. Exam shows JVP {jvp} cm, "
            f"{lungs} and {edema} edema, with {vitals}. Labs: {labs}. {' '.join(events)} {diuretic} {dm} {dispo}{extra}")


def discharge_note(p, course, plan, bits, rng):
    w = bits["w"]
    total_net = sum(d["net_L"] for d in course)
    loss = round(p["Weight_kg"] - plan["weight"], 1)
    peak = max(course, key=lambda d: d["cr"])
    po_date = course[-2]["date"]
    changes = " ".join(change_prose(ch, w) for ch in plan["changes"]) or "No medication changes were made."
    deferred = (" " + " ".join(f"{d[0].upper()}{d[1:]}." for d in plan["deferred"])) if plan["deferred"] else ""
    icd = (f" With an LVEF of {p['EF_pct']}%, the LVEF should be reassessed after at least 90 days of optimized GDMT "
           f"to decide on ICD/CRT." if p["EF_pct"] <= 35 else "")
    o2 = f" Oxygen was weaned to room air on {course[2]['date'].isoformat()}." if "NC" in p["SpO2"] else ""
    extra = sprinkle(rng, [
        ("Telemetry showed no significant arrhythmia." if "atrial fibrillation" not in p["_comorbid"]
         else "Atrial fibrillation stayed rate controlled on telemetry."),
        f"PT cleared {w['him']} for discharge home.",
        f"Iron studies showed {plan['iron_summary']}." if plan.get("iron_summary") else None,
        "There was no hypoglycemia during the stay.",
    ], chance=0.6)
    dispo_extra = sprinkle(rng, [
        "Home health nursing was arranged for weight, blood pressure and medication checks.",
        f"{w['He']} was given a home scale.",
        f"Teach-back was completed with {w['him']} and {w['his']} {bits['family'].lower()}.",
        "No results are pending.",
        "More than 30 minutes were spent on discharge coordination.",
    ], chance=0.6)
    return (
        f"{w['ref']} was admitted on {p['Admit_Date']} and discharged on {plan['date'].isoformat()} after a "
        f"{p['LOS_days']}-day stay for acute decompensated {p['HF_Type']} (EF {p['EF_pct']}%), precipitated by "
        f"{bits['precip_short']}. {w['He']} was diuresed with {p['IV_Loop_Diuretic']} and "
        f"{rng.choice(['transitioned', 'changed'])} to oral furosemide on {po_date.isoformat()} with a stable weight. "
        f"{w['He']} was net negative {fmt(total_net)} L, and {w['his']} weight fell from {p['Weight_kg']} kg to "
        f"{fmt(plan['weight'])} kg ({fmt(loss)} kg). Creatinine peaked at {fmt(p['Creatinine_peak'])} on "
        f"{peak['date'].isoformat()} and improved to {fmt(plan['cr'])} by discharge (baseline "
        f"{fmt(p['Creatinine_baseline'])}); discharge potassium was {plan['k']} and eGFR {plan['egfr']}. Glucose was "
        f"controlled on basal-correctional insulin.{o2} {bits['dc_action']}{extra}\n\n"
        f"Diagnoses at discharge were acute on chronic {HF_LABEL[p['HF_Type']]}, along with {', '.join(p['_comorbid'])}. "
        f"{w['He']} left stable and euvolemic, walking independently and saturating {course[-1]['spo2']}.\n\n"
        f"{changes}{deferred} {w['His']} discharge medications are {med_list(plan['meds'])}.\n\n"
        f"{w['He']} should follow a 2 g sodium diet with 1.5-2 L of fluid a day, weigh every morning, and call the heart "
        f"failure clinic for a gain of more than 1 kg in a day or 2 kg in a week, or worse breathing."
        f"{' Empagliflozin should be held on sick days or days of poor intake.' if has(plan['meds'], 'empagliflozin') else ''}"
        f"{' Hypoglycemia recognition was reviewed and a glucometer provided.' if any('glargine' in m for m in plan['meds']) else ''}"
        f"{dispo_extra} The heart failure nurse will call within 72 hours, cardiology will see {w['him']} in 7-14 days "
        f"with a BMP, and {w['he']} should see {w['his']} PCP in 2-4 weeks.{icd}"
    )


def nursing_notes(p, course, plan, bits, rng):
    """Admission nursing assessment, shift notes on some days, and a discharge note."""
    w = bits["w"]
    out = []
    d1 = course[0]
    ev1 = " ".join(e + " per protocol." for e in (d1["k_event"], d1["mg_event"]) if e)
    out.append(("Nursing Note", "Nursing", d1["date"],
        f"{w['ref']} arrived on the unit from the ED {rng.choice(['by stretcher', 'by wheelchair'])} around "
        f"{rng.randint(13, 22)}:{rng.choice(['05', '20', '35', '50'])}. Alert and oriented, saturating {p['SpO2']}. "
        f"Admission standing weight {p['Weight_kg']} kg. {bits['edema']} pitting edema in both legs; skin otherwise "
        f"intact with a Braden score of {rng.randint(16, 20)}. Morse fall score {rng.randint(25, 45)}, so fall "
        f"precautions are in place. Telemetry placed showing {rhythm(p, p['HR_bpm'])}. Oriented to the room and call "
        f"light; strict intake and output explained with a urinal at the bedside, along with the 2 g sodium diet and "
        f"1.5 L fluid limit. {ev1}".strip()))
    for prev, day in zip(course, course[1:-1]):
        if rng.random() > 0.4:
            continue
        ev = " ".join(e + " as ordered." for e in (day["k_event"], day["mg_event"]) if e)
        out.append(("Nursing Note", "Nursing", day["date"],
            f"{rng.choice(['Night shift', 'Day shift', 'Shift'])} summary for {w['ref']}: "
            f"{rng.choice(['slept most of the night', 'rested comfortably', 'up to the chair for meals'])}, "
            f"{'no shortness of breath at rest' if day['day'] > 2 else 'mild shortness of breath with exertion'}. "
            f"Standing weight this morning {fmt(day['weight'])} kg. Intake and output for the past 24 hours net negative "
            f"{fmt(prev['net_L'])} L. Saturating {day['spo2']}. Fingersticks {day['glucose'][0]}-{day['glucose'][1]}, "
            f"insulin given per orders. {ev}"
            f"{sprinkle(rng, ['Ambulated in the hallway with standby assist.', 'Reinforced the fluid limit.', 'No falls this shift.', 'IV site clean, dry and intact.'], 0.7, 2)}".strip()))
    out.append(("Nursing Note", "Nursing", plan["date"],
        f"Discharge teaching completed with {w['ref']}"
        f"{' and ' + w['his'] + ' ' + bits['family'].lower() if rng.random() < 0.6 else ''} using teach-back on daily "
        f"weights, sodium and fluid limits, medications and when to call. Discharge weight {fmt(plan['weight'])} kg. "
        f"Peripheral IV removed with the catheter intact. Left the unit "
        f"{rng.choice(['by wheelchair', 'ambulatory'])} with belongings and prescriptions sent to the pharmacy."))
    return out


def procedure_note(p, date_, rng, w):
    af = "atrial fibrillation" in p["_comorbid"]
    rv = "mildly reduced RV function" if is_reduced(p["HF_Type"]) else "normal RV size and function"
    quality = "technically limited by body habitus" if p["BMI"] >= 35 else "of adequate quality"
    return (f"Bedside transthoracic echocardiogram performed for acute decompensated heart failure; the study was "
            f"{quality}{' and done in atrial fibrillation' if af else ''}. It shows {echo_text(p)}, with {rv}. The IVC "
            f"is dilated at {round(rng.uniform(2.2, 2.6), 1)} cm with less than 50% respiratory variation, consistent "
            f"with elevated right atrial pressure. There is no pericardial effusion. Compared with the prior study the "
            f"LVEF is unchanged at {p['EF_pct']}%. {w['He']} tolerated the study well; no complications.")


def consult_note(p, course, plan, bits, rng):
    """Assessment & Plan note from an inpatient consult; recommendations mirror the actual discharge plan."""
    w = bits["w"]
    net = course[0]["net_L"]
    if is_reduced(p["HF_Type"]) or p["HF_Type"] == "HFmrEF":
        gdmt = [change_prose(ch, w).replace("We started", "start").replace("We stopped", "stop")
                .replace("We held", "hold").replace("We resumed", "resume").replace("We changed", "change").rstrip(".")
                for ch in plan["changes"] if drug(ch.split(": ", 1)[1]) in
                ("carvedilol", "metoprolol", "losartan", "spironolactone", "empagliflozin", "amlodipine", "lisinopril",
                 "sacubitril-valsartan")]
        recs = ("; ".join(gdmt) if gdmt else "no changes to guideline-directed therapy")
        deferred = (" " + " ".join(f"{d[0].upper()}{d[1:]}." for d in plan["deferred"])) if plan["deferred"] else ""
        icd = (f" With an EF of {p['EF_pct']}%, reassess the EF after 90 days of optimized therapy before any ICD "
               f"decision." if p["EF_pct"] <= 35 else "")
        return ("Cardiology", (
            f"Cardiology was asked to see {w['ref']} for acute decompensated {p['HF_Type']} (EF {p['EF_pct']}%). "
            f"{w['He']} is responding to {p['IV_Loop_Diuretic']}, net negative {fmt(net)} L so far, and remains "
            f"congested. We agree with continuing IV diuresis to euvolemia and transitioning to an oral loop diuretic "
            f"with a 24-hour observation before discharge. For guideline-directed therapy at discharge we recommend: "
            f"{recs}.{deferred}{icd} We will see {w['him']} in heart failure clinic within 2 weeks of discharge."))
    glargine = any("glargine" in m for m in plan["meds"])
    met = next((m for m in plan["meds"] if drug(m) in ("metformin", "linagliptin")), None)
    return ("Endocrinology", (
        f"The inpatient diabetes team was asked to help with glucose management for {w['ref']}, whose HbA1c is "
        f"{p['HbA1c_pct']}%. Fingersticks are running {course[1]['glucose'][0]}-{course[1]['glucose'][1]} on basal "
        f"insulin with lispro correction, without hypoglycemia. We recommend continuing the current inpatient regimen. "
        f"At discharge we recommend {'adding insulin glargine 10 units nightly' if glargine else 'no basal insulin'}"
        f"{', continuing ' + met if met else ''}"
        f"{', and starting empagliflozin 10 mg daily' if any(ch.startswith('NEW: empagliflozin') for ch in plan['changes']) else ''}, "
        f"with endocrinology follow-up in about 3 months and a repeat HbA1c."))


def patient_instructions(p, plan, bits):
    w = bits["w"]
    return (f"{w['first']}, you were in the hospital because fluid built up from your heart failure. We removed about "
            f"{fmt(p['Weight_kg'] - plan['weight'])} kg of fluid. Your weight when you left was {fmt(plan['weight'])} kg; "
            f"weigh yourself every morning after using the bathroom and before breakfast, and call the heart failure "
            f"clinic if you gain more than 1 kg in a day or 2 kg in a week, or if your breathing gets worse, your legs "
            f"swell, or you cannot lie flat. Keep salt under 2 grams a day and drink no more than 1.5 to 2 liters of fluid "
            f"a day. Your medicines now are: {med_list(plan['meds'])}. "
            f"{'Do not take ibuprofen, naproxen or other NSAIDs; acetaminophen is safer for pain. ' if p['_precip'] == 7 else ''}"
            f"{'Skip empagliflozin on days you are sick and cannot eat or drink normally. ' if has(plan['meds'], 'empagliflozin') else ''}"
            f"{'Check your sugar before breakfast and at bedtime; if it is under 70, take 15 g of fast sugar and recheck. ' if any('glargine' in m for m in plan['meds']) else ''}"
            f"A nurse will call you in 2-3 days, and you will see cardiology in 1-2 weeks and your primary doctor in "
            f"2-4 weeks. Call 911 for chest pain or severe shortness of breath.")


# ---------------------------------------------------------------------------
# Encounters
# ---------------------------------------------------------------------------

def iron_studies(p, rng):
    """Iron study text consistent with the patient's iron status (ESC/ACC definition of iron deficiency)."""
    if p["_iron_deficient"]:
        if rng.random() < 0.6:
            return f"ferritin {rng.randint(18, 95)} ng/mL and TSAT {rng.randint(8, 18)}%, consistent with absolute iron deficiency"
        return f"ferritin {rng.randint(110, 280)} ng/mL and TSAT {rng.randint(9, 18)}%, consistent with functional iron deficiency"
    return f"ferritin {rng.randint(160, 420)} ng/mL and TSAT {rng.randint(22, 36)}%, without iron deficiency"


def build_encounters(p: dict, rng: random.Random) -> tuple[list[dict], dict, list[dict]]:
    """Return (encounters, discharge plan, hospital course). Each encounter has a list of notes."""
    admit = date.fromisoformat(p["Admit_Date"])
    dob = date.fromisoformat(p["DOB"])
    c = p["_comorbid"]
    w = who(p)
    family = rng.choice(["Wife" if p["Sex"] == "M" else "Husband", "Daughter", "Son"])
    precip_sentence, dc_action = PRECIPITANTS[p["_precip"]]
    precip_sentence = precip_sentence.format(pos=w["his"], Family=family)
    p["Precipitant"] = precip_sentence
    p["_iron_deficient"] = rng.random() < 0.6
    p["_echo"] = make_echo(p, rng)
    iron_text = iron_studies(p, rng) if "anemia" in c else None
    course = hospital_course(p, rng)
    plan = discharge_plan(p, course, rng)
    plan["iron_summary"] = iron_text
    d1 = course[0]
    smoke, social_text = social(p, rng, w)
    p["Smoking_Status"] = smoke.split(",")[0]
    others = [x for x in c if x != "T2DM"]
    pcp_pre_date = admit - timedelta(days=rng.randint(21, 90))
    hgb = hgb_for(p, rng)
    p["Hemoglobin_g_dL"] = hgb
    p["Sodium_mEq_L"] = d1["na"]
    bits = {
        "w": w, "precip": precip_sentence, "family": family,
        "precip_short": ["medication cost and transportation barriers to diuretic adherence", "running out of furosemide",
                         "medication non-adherence", "stopping furosemide on " + w["his"] + " own",
                         "dietary sodium indiscretion", "dietary sodium indiscretion", "dietary sodium indiscretion",
                         "NSAID (ibuprofen) use"][p["_precip"]],
        "dc_action": dc_action,
        "hx": ", ".join(others[:-1]) + (", and " if len(others) > 1 else "") + others[-1],
        "jvp": rng.randint(12, 16), "pillows": rng.randint(2, 4),
        "gain": max(2, round(p["Weight_kg"] - plan["weight"])),
        "edema": rng.choice(["2+", "3+"]), "edema_level": rng.choice(["mid-shins", "knees"]),
        "lung_extra": " with dullness at the bases" if p["BNP_pg_mL"] > 1200 else "",
        "effusion": " with small bilateral pleural effusions" if p["BNP_pg_mL"] > 1200 else " without effusion",
        "trop1": rng.randint(14, 30), "bun": int(p["Creatinine_baseline"] * rng.uniform(16, 22)),
        "hgb": hgb, "wbc": round(rng.uniform(5.5, 9.5), 1), "plt": rng.randint(170, 320),
        "dry": round(plan["weight"]), "a1c_date": pcp_pre_date.isoformat(), "social": social_text,
    }
    bits["trop2"] = bits["trop1"] + rng.randint(0, 3)

    dc_furo = next(m for m in plan["meds"] if drug(m) == "furosemide")
    ctx = {"w": w, "family": family, "iron_text": iron_text, "dc_furosemide": dc_furo}
    total_net = 0.0
    notes = [("ED Note", "Emergency Medicine", admit, ed_note(p, d1, bits, rng)),
             ("H&P Note", "Hospital Medicine", admit, hp_note(p, d1, bits, rng))]
    for prev, day in zip(course, course[1:-1]):
        total_net += prev["net_L"]
        notes.append(("Progress Note", "Hospital Medicine", day["date"], progress_note(p, day, prev, total_net, rng, ctx)))
    notes += nursing_notes(p, course, plan, bits, rng)
    if rng.random() < 0.5:
        notes.append(("Procedure Note", "Cardiology (Echo Lab)", course[1]["date"], procedure_note(p, course[1]["date"], rng, w)))
    if rng.random() < 0.45:
        service, text = consult_note(p, course, plan, bits, rng)
        notes.append(("Assessment & Plan Note", service, course[1]["date"], text))
    notes.append(("Discharge Summary", "Hospital Medicine", plan["date"], discharge_note(p, course, plan, bits, rng)))
    if rng.random() < 0.8:
        notes.append(("Patient Instructions", "Hospital Medicine", plan["date"], patient_instructions(p, plan, bits)))
    notes.sort(key=lambda n: n[2])
    encounters = [{"date": admit, "type": "Inpatient", "notes": notes}]

    # Which optional encounters this patient has (2-8 encounters in total).
    keys = ["hf_call", "cards_fu", "pcp_fu", "endo_fu", "cards_pre", "endo_pre", "lab_call", "portal_msg", "misc_doc"]
    n_total = rng.choices(range(2, 9), weights=[14, 18, 18, 16, 14, 11, 9])[0]
    chosen = set(rng.sample(keys, n_total - 2))

    # Pre-admission PCP visit (required: outpatient encounter within 12 months).
    goal_pre = a1c_goal(age_at(dob, pcp_pre_date))
    pre_k = round(rng.uniform(4.0, 4.9), 1) if p["Potassium_mEq_L"] < 5.5 else round(rng.uniform(4.8, 5.2), 1)
    a1c_line = (f"Diabetes is above goal (< {goal_pre}%), so we reviewed diet and {w['he']} will follow up with endocrinology."
                if p["HbA1c_pct"] >= goal_pre else f"Diabetes is at goal (< {goal_pre}%); continue the current regimen.")
    pcp_extra = sprinkle(rng, [
        "PHQ-2 was negative.", f"{w['His']} home blood pressure log shows systolic readings in the 130s-140s.",
        "Influenza vaccine given today." if pcp_pre_date.month in (9, 10, 11, 12, 1) else None,
        f"I asked {w['him']} to bring all medication bottles to the next visit.",
        f"We discussed walking 20 minutes most days as tolerated.",
    ], chance=0.5)
    encounters.append({"date": pcp_pre_date, "type": "Outpatient", "notes": [(
        "Outpatient PCP Visit", "Primary Care", pcp_pre_date,
        f"{w['ref']} came in for a routine visit for {w['his']} {p['HF_Type']} (EF {p['EF_pct']}%), diabetes and "
        f"{', '.join(others)}. {w['He']} has stable exertional dyspnea (NYHA class II) without orthopnea, home fasting "
        f"sugars mostly {rng.choice(['140-190', '130-180', '150-200'])}, and no chest pain or hypoglycemia. "
        f"{w['He']} takes {med_list(p['_home'])}. Blood pressure today was {rng.randint(128, 148)}/{rng.randint(72, 86)}, "
        f"heart rate {rng.randint(66, 84)}, weight {round(plan['weight'] + rng.uniform(0, 1.5), 1)} kg. JVP is not "
        f"elevated, lungs are clear, there is trace ankle edema, and the monofilament foot exam is intact. Labs today: "
        f"HbA1c {p['HbA1c_pct']}%, creatinine {fmt(p['Creatinine_baseline'])} (eGFR {p['eGFR_baseline']}), potassium "
        f"{pre_k}. Heart failure is compensated, so we will continue the regimen and I reinforced the sodium limit and "
        f"daily weights. {a1c_line} Annual retinal exam ordered.{pcp_extra} Return in 3 months."
    )]})

    meds_now = list(plan["meds"])
    dc_date, w_dc = plan["date"], plan["weight"]

    if "hf_call" in chosen:
        call_date = dc_date + timedelta(days=rng.randint(2, 3))
        call_extra = sprinkle(rng, [
            "A home health nurse visit is set for tomorrow.",
            f"{w['His']} {family.lower()} is helping with the pill organizer.",
            f"{w['He']} is weighing every morning before breakfast.",
            f"{w['He']} felt mildly dizzy on standing yesterday, now resolved, and was advised to rise slowly." if rng.random() < 0.4 else None,
        ], chance=0.5)
        encounters.append({"date": call_date, "type": "Telephone", "notes": [(
            "Telephone Encounter", "HF Clinic RN", call_date,
            f"Called {w['ref']} {(call_date - dc_date).days} days after discharge. {w['He']} says {w['his']} breathing is "
            f"stable with no orthopnea. Home weight is {fmt(w_dc + rng.uniform(-0.3, 0.4))} kg against a discharge weight "
            f"{fmt(w_dc)} kg. All discharge medications were filled, and we went through the list by teach-back, "
            f"including the changes ({'; '.join(ch.split(' (')[0].split(': ', 1)[1] for ch in plan['changes']) or 'none'}). "
            f"{w['He']} is keeping to the 2 g sodium diet.{call_extra} The cardiology appointment is confirmed and we "
            f"reviewed when to call."
        )]})

    if "lab_call" in chosen:
        lab_date = dc_date + timedelta(days=rng.randint(5, 7))
        spiro_new = any(ch.startswith("NEW: spironolactone") for ch in plan["changes"])
        k_lab = round(min(plan["k"] + (0.2 if spiro_new else rng.uniform(-0.1, 0.2)), 5.0), 1)
        cr_lab = round(plan["cr"] + rng.choice([-0.1, 0.0, 0.1]), 1)
        gfr_lab = egfr(cr_lab, p["Age"], p["Sex"])
        kcl = any("potassium chloride" in m for m in plan["meds"])
        advice = (f"{w['He']} will finish the 7-day potassium chloride course and then stop." if kcl and k_lab >= 4.0
                  else f"Potassium is still low-normal, so {w['he']} will finish the potassium chloride course and we will recheck." if kcl
                  else "No changes needed.")
        encounters.append({"date": lab_date, "type": "Telephone", "notes": [(
            "Telephone Encounter", "HF Clinic RN", lab_date,
            f"Called {w['ref']} with the BMP drawn after discharge: creatinine {fmt(cr_lab)} (eGFR {gfr_lab}) and "
            f"potassium {k_lab}{', reassuring after starting spironolactone' if spiro_new else ''}. {advice} "
            f"{w['He']} understood and has no questions."
        )]})

    k_fu = round(min(plan["k"] + (0.3 if any(ch.startswith("NEW: spironolactone") for ch in plan["changes"])
                                  else rng.uniform(-0.1, 0.2)), 5.0), 1)
    cr_fu = round(plan["cr"] + rng.choice([-0.1, 0.0, 0.0, 0.1]), 1)
    gfr_fu = egfr(cr_fu, p["Age"], p["Sex"])
    if "cards_fu" in chosen:
        cards_date = dc_date + timedelta(days=rng.randint(7, 14))
        sbp_fu, hr_fu = rng.randint(108, 132), rng.randint(64, 82)
        titration = []
        if is_reduced(p["HF_Type"]):
            if hr_fu > 70 and sbp_fu >= 100:
                for old, new in [("carvedilol 3.125 mg BID", "carvedilol 6.25 mg BID"),
                                 ("carvedilol 6.25 mg BID", "carvedilol 12.5 mg BID"),
                                 ("carvedilol 12.5 mg BID", "carvedilol 25 mg BID"),
                                 ("metoprolol succinate 25 mg daily", "metoprolol succinate 50 mg daily"),
                                 ("metoprolol succinate 50 mg daily", "metoprolol succinate 100 mg daily")]:
                    if old in meds_now:
                        meds_now[meds_now.index(old)] = new
                        titration.append(f"increase {old} to {new} (heart rate {hr_fu}, systolic {sbp_fu})")
                        break
            # One new GDMT class (or switch) per visit: missing RAAS > missing MRA > ARNI switch.
            eligible = k_fu <= 5.0 and gfr_fu >= 30 and sbp_fu >= 100
            acei_arb = next((m for m in meds_now if drug(m) in ("losartan", "lisinopril")), None)
            if eligible and not has(meds_now, "losartan", "lisinopril", "sacubitril-valsartan"):
                meds_now.append("losartan 25 mg daily")
                titration.append(f"start losartan 25 mg daily (potassium {k_fu}, eGFR {gfr_fu}, systolic {sbp_fu})")
            elif not has(meds_now, "empagliflozin") and gfr_fu >= 20 and sbp_fu >= 100:
                meds_now.append("empagliflozin 10 mg daily")
                titration.append(f"start empagliflozin 10 mg daily (deferred SGLT2 inhibitor; eGFR {gfr_fu})")
            elif eligible and k_fu < 5.0 and not has(meds_now, "spironolactone"):
                spiro = spironolactone_for(gfr_fu)
                meds_now.append(spiro)
                titration.append(f"start {spiro} (potassium {k_fu}, eGFR {gfr_fu}) with a BMP in 1 week")
            elif eligible and acei_arb:
                meds_now[meds_now.index(acei_arb)] = "sacubitril-valsartan 24-26 mg BID"
                washout = " after a 36-hour ACE-inhibitor washout" if drug(acei_arb) == "lisinopril" else ""
                titration.append(f"switch {acei_arb} to sacubitril-valsartan 24-26 mg BID{washout}")
        elif not has(meds_now, "empagliflozin") and gfr_fu >= 20 and sbp_fu >= 100:
            meds_now.append("empagliflozin 10 mg daily")
            titration.append(f"start empagliflozin 10 mg daily (deferred SGLT2 inhibitor; eGFR {gfr_fu})")
        titr_text = ("Today we will " + "; and ".join(titration) + "." if titration else
                     "No titration today, " + ("as heart rate, blood pressure or labs are at their limits."
                                               if is_reduced(p["HF_Type"]) else "since therapy is appropriate for the EF category."))
        cards_extra = sprinkle(rng, [
            f"{w['He']} walked {rng.randint(280, 420)} m on a 6-minute walk.",
            f"KCCQ-12 summary score was {rng.randint(45, 75)}.",
            f"{w['His']} home weight log is stable within 0.5 kg.",
            "We talked about the sodium in restaurant meals." if p["_precip"] in (4, 5, 6) else None,
        ], chance=0.5)
        icd = (" Repeat echo in 3 months on optimized therapy to reassess the LVEF for ICD/CRT."
               if p["EF_pct"] <= 35 else "")
        cards_notes = [(
            "Cardiology Follow-up", "Cardiology", cards_date,
            f"{w['ref']} returns {(cards_date - dc_date).days} days after discharge for heart failure. {w['He']} is NYHA "
            f"class II with no orthopnea or PND, and weighs {fmt(w_dc + rng.uniform(-0.5, 0.5))} kg (discharge "
            f"{fmt(w_dc)} kg).{cards_extra} Blood pressure is {sbp_fu}/{rng.randint(64, 80)} and heart rate {hr_fu}; JVP is "
            f"7 cm, lungs are clear and there is no edema. BMP shows creatinine {fmt(cr_fu)} (eGFR {gfr_fu}) and "
            f"potassium {k_fu}. {w['His']} current medications are {med_list(plan['meds'])}. {w['He']} is euvolemic on "
            f"the current diuretic dose. {titr_text} Repeat BMP in 1-2 weeks.{icd} Cardiac rehab referral placed; "
            f"return in 4-6 weeks."
        )]
        if rng.random() < 0.5:
            cards_notes.append(("Letter", "Cardiology", cards_date,
                f"Dear colleague, I saw our mutual patient {w['full']} in heart failure clinic on {cards_date.isoformat()}, "
                f"{(cards_date - dc_date).days} days after {w['his']} admission for decompensated {p['HF_Type']} "
                f"(EF {p['EF_pct']}%). {w['He']} is euvolemic and NYHA class II, with creatinine {fmt(cr_fu)} and "
                f"potassium {k_fu}. {titr_text} After today {w['his']} medications are {med_list(meds_now)}. We will "
                f"repeat a BMP in 1-2 weeks and see {w['him']} again in 4-6 weeks. Thank you for allowing us to share "
                f"in {w['his']} care. Sincerely, Heart Failure Clinic"))
        if titration and rng.random() < 0.5:
            cards_notes.append(("Patient Instructions", "Cardiology", cards_date,
                f"{w['first']}, today we made these changes: " + "; ".join(t.split(" (")[0] for t in titration)
                + f". Your full medicine list is {med_list(meds_now)}. Please get a blood test in 1-2 weeks, keep "
                  f"weighing yourself every morning, and call if you feel dizzy or lightheaded."))
        encounters.append({"date": cards_date, "type": "Outpatient", "notes": cards_notes})

    if "pcp_fu" in chosen:
        pcp_date = dc_date + timedelta(days=rng.randint(16, 30))
        pcp_fu_extra = sprinkle(rng, [
            "PHQ-2 was negative.", f"We discussed advance care planning and {w['he']} wishes to remain full code.",
            "Referred to diabetes self-management education.",
            "Knee pain is controlled with acetaminophen and NSAIDs are being avoided." if p["_precip"] == 7 else None,
        ], chance=0.5)
        encounters.append({"date": pcp_date, "type": "Outpatient", "notes": [(
            "Outpatient PCP Visit", "Primary Care", pcp_date,
            f"Hospital follow-up for {w['ref']}, discharged {dc_date.isoformat()} after decompensated heart failure. "
            f"{w['He']} feels well and is "
            f"{rng.choice(['walking 2 blocks without dyspnea', 'back to usual activities', 'doing light housework without dyspnea'])}. "
            f"We reconciled medications against the discharge list. Blood pressure {rng.randint(112, 134)}/"
            f"{rng.randint(66, 80)}, heart rate {rng.randint(64, 80)}, weight {fmt(w_dc + rng.uniform(-0.6, 0.6))} kg, "
            f"no edema. Home fasting sugars are 110-160 without hypoglycemia, and influenza and pneumococcal vaccines "
            f"are up to date.{pcp_fu_extra} Heart failure is stable on therapy managed by cardiology and diabetes is "
            f"improving; continue the current plan and return in 3 months."
        )]})

    if "portal_msg" in chosen:
        msg_date = dc_date + timedelta(days=rng.randint(5, 40))
        topics = [
            ("I've been peeing a lot more since starting the new diabetes pill. Is that normal?",
             f"That is an expected effect of empagliflozin. Stay within your 1.5-2 L fluid limit, skip it on sick days, "
             f"and call if you feel dizzy or your weight drops more than 1 kg below {fmt(w_dc)} kg.")
            if has(plan["meds"], "empagliflozin") else None,
            ("My knee hurts. Can I take Advil?",
             "Please avoid Advil, Aleve and other NSAIDs because they can make heart failure and kidney function worse. "
             "Acetaminophen (Tylenol) up to 3 g a day is safer."),
            ("My weight was up half a kilo this morning. Should I worry?",
             "Half a kilo can be normal day-to-day change. Call us if you gain more than 1 kg in a day or 2 kg in a week, "
             "or if your breathing or swelling gets worse."),
            ("Can I get a refill of my atorvastatin?", "Refill sent to your pharmacy for 90 days."),
        ]
        q, a = rng.choice([t for t in topics if t])
        encounters.append({"date": msg_date, "type": "Patient Portal", "notes": [(
            "Communication Body", "HF Clinic RN", msg_date,
            f"Message from {w['full']} through the patient portal: \"{q}\" Reply from the heart failure clinic nurse: "
            f"Hello {w['first']}, thank you for reaching out. {a} Please call the clinic with any other concerns."
        )]})

    if "endo_fu" in chosen:
        endo_date = dc_date + timedelta(days=rng.randint(80, 100))
        drop = (1.2 if any("glargine" in m for m in plan["meds"]) else 0) + \
               (0.6 if plan["egfr"] >= 45 and has(plan["meds"], "empagliflozin") else 0.2)
        a1c_new = round(max(6.6, p["HbA1c_pct"] - drop - rng.uniform(0, 0.3)), 1)
        goal = a1c_goal(age_at(dob, endo_date))
        if a1c_new < goal:
            endo_plan = f"HbA1c is at goal (< {goal}%), so we will continue the current regimen."
        elif not is_reduced(p["HF_Type"]) and p["BMI"] >= 27:
            why = ("it also improves symptoms in obesity-related HFpEF" if p["HF_Type"] == "HFpEF"
                   else "it helps both glucose and weight")
            endo_plan = (f"HbA1c is above goal (< {goal}%) with a BMI of {p['BMI']}, so we will start semaglutide "
                         f"0.25 mg SC weekly for 4 weeks, then 0.5 mg weekly, because {why}; GI side effects were reviewed.")
            if has(meds_now, "linagliptin"):
                endo_plan += " Stop linagliptin, since a DPP-4 inhibitor adds nothing to a GLP-1 RA."
        elif any("glargine" in m for m in plan["meds"]):
            endo_plan = (f"HbA1c is above goal (< {goal}%), so {w['he']} will titrate insulin glargine by 2 units every 3 "
                         f"days to a fasting glucose of 100-130, with hypoglycemia precautions reviewed.")
        else:
            endo_plan = (f"HbA1c is above goal (< {goal}%), so we will start insulin glargine 10 units nightly and "
                         f"titrate by 2 units every 3 days to a fasting glucose of 100-130.")
        on_raas = has(meds_now, "losartan", "lisinopril", "sacubitril-valsartan")
        uacr = rng.randint(40, 260) if on_raas and rng.random() < 0.5 else rng.randint(8, 28)
        endo_extra = sprinkle(rng, [
            f"We discussed a continuous glucose monitor and {w['he']} is interested.", "The statin is continued.",
            "Dietitian follow-up arranged.",
            "We reviewed sick-day rules for empagliflozin." if has(meds_now, "empagliflozin") else None,
        ], chance=0.5)
        dm_meds = "; ".join(m for m in meds_now if drug(m) in ("metformin", "linagliptin", "empagliflozin", "insulin"))
        endo_notes = [(
            "Endocrinology Visit", "Endocrinology", endo_date,
            f"{w['ref']} is seen for diabetes 3 months after {w['his']} heart failure admission. HbA1c today is {a1c_new}% "
            f"(from {p['HbA1c_pct']}% before admission) on {dm_meds}, without hypoglycemia"
            f"{' or genital mycotic infection on empagliflozin' if has(meds_now, 'empagliflozin') else ''}. Creatinine is "
            f"{fmt(cr_fu)} (eGFR {gfr_fu}) and the urine albumin-to-creatinine ratio is {uacr} mg/g"
            f"{' on a RAAS inhibitor' if uacr >= 30 else ''}. Sensation is intact on the foot exam with no ulcers, and "
            f"ophthalmology found no diabetic retinopathy. {endo_plan}"
            f"{' The SGLT2 inhibitor continues for cardiorenal protection.' if has(meds_now, 'empagliflozin') else ''}"
            f"{endo_extra} Return in 3 months."
        )]
        if rng.random() < 0.4:
            endo_notes.append(("Letter", "Endocrinology", endo_date,
                f"Dear {w['ref']}, your HbA1c from {endo_date.isoformat()} was {a1c_new}%, compared with "
                f"{p['HbA1c_pct']}% before your hospital stay. Your goal is less than {goal}%. "
                + ("You are at your goal. Keep taking your diabetes medicines as you are now. "
                   if a1c_new < goal else "This is still above your goal, so we are adjusting your treatment as we discussed at your visit. ")
                + "Your kidney numbers are stable. Please call us with any questions. Sincerely, Endocrinology Clinic"))
        encounters.append({"date": endo_date, "type": "Outpatient", "notes": endo_notes})

    if "cards_pre" in chosen:
        cards_pre = admit - timedelta(days=rng.randint(120, 240))
        gaps = (["an MRA"] if is_reduced(p["HF_Type"]) and not has(p["_home"], "spironolactone")
                and p["eGFR_baseline"] >= 30 else []) + (["an SGLT2 inhibitor"] if p["eGFR_baseline"] >= 20 else [])
        reason = rng.choice([f"{w['he']} prefers to wait because of cost and we will revisit after a benefits review",
                             f"{w['he']} wants to talk with family first",
                             "we will wait for a repeat BMP and start at the next visit if potassium and renal function allow"])
        gap_text = (f"We discussed adding {' and '.join(gaps)}; {reason}." if gaps
                    else "Therapy is appropriate for the EF category and renal function.")
        encounters.append({"date": cards_pre, "type": "Outpatient", "notes": [(
            "Cardiology Clinic Visit", "Cardiology", cards_pre,
            f"Routine heart failure visit for {w['ref']}, who is NYHA class II and weighs "
            f"{round(plan['weight'] + rng.uniform(-1, 1), 1)} kg, with blood pressure {rng.randint(126, 146)}/"
            f"{rng.randint(70, 86)} and heart rate {rng.randint(66, 82)}; {w['he']} is euvolemic. Echo today shows "
            f"{echo_text(p)}. {w['He']} takes {med_list(p['_home'])}. Chronic {p['HF_Type']} is compensated. {gap_text} "
            f"Continue the current regimen, sodium limit and daily weights."
            f"{sprinkle(rng, ['We encouraged regular walking.', 'We reviewed the signs of decompensation.'], 0.4, 1)} "
            f"Return in 6 months."
        )]})

    if "endo_pre" in chosen:
        endo_pre = admit - timedelta(days=rng.randint(95, 180))
        a1c_prior = round(p["HbA1c_pct"] + rng.uniform(-0.6, 0.2), 1)
        goal = a1c_goal(age_at(dob, endo_pre))
        status = "above goal" if a1c_prior >= goal else "at goal"
        sglt2 = ("We recommended an SGLT2 inhibitor for glucose and heart/kidney protection and submitted a prior "
                 "authorization." if p["eGFR_baseline"] >= 20
                 else f"An SGLT2 inhibitor is not appropriate at eGFR {p['eGFR_baseline']}.")
        encounters.append({"date": endo_pre, "type": "Outpatient", "notes": [(
            "Endocrinology Visit", "Endocrinology", endo_pre,
            f"{w['ref']} has had type 2 diabetes since {p['_dm_year']}. HbA1c is {a1c_prior}%, which is {status} "
            f"(< {goal}%), on {'; '.join(m for m in p['_home'] if drug(m) in ('metformin', 'linagliptin'))}, with an eGFR "
            f"of {p['eGFR_baseline']}. {rng.choice(['There have been some dietary lapses', 'Adherence is good', 'Glucose is checked once a day'])}, "
            f"and there is no hypoglycemia. {sglt2} Diabetes education referral placed; return in 3 months."
        )]})

    if "misc_doc" in chosen:
        options = [
            (dc_date + timedelta(days=rng.randint(20, 60)),
             f"Prior authorization for empagliflozin 10 mg daily approved for 12 months for {w['full']}."
             if has(plan["meds"], "empagliflozin") else None),
            (admit - timedelta(days=rng.randint(200, 300)),
             f"Outside ophthalmology report scanned into the chart for {w['full']}: dilated exam without diabetic retinopathy."),
            (dc_date + timedelta(days=rng.randint(30, 70)),
             f"{w['full']} called to reschedule a clinic appointment because of transportation; new date given."),
        ]
        when, text = rng.choice([o for o in options if o[1]])
        encounters.append({"date": when, "type": "Documentation", "notes": [("NULL", "Health Information Management", when, text)]})

    encounters.sort(key=lambda e: e["date"])
    return encounters, plan, course


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def rule_check(p: dict, plan: dict, course: list[dict], encounters: list[dict]) -> list[str]:
    issues = []
    c = set(p["_comorbid"])
    home, dc = p["_home"], plan["meds"]
    admit = date.fromisoformat(p["Admit_Date"])

    if age_at(date.fromisoformat(p["DOB"]), admit) != p["Age"]:
        issues.append("age does not match DOB at admission")
    lo, hi = EF_DEFINITION[p["HF_Type"].split()[0]]
    if not lo <= p["EF_pct"] <= hi:
        issues.append(f"EF {p['EF_pct']} outside {p['HF_Type']} definition")
    if egfr(p["Creatinine_baseline"], p["Age"], p["Sex"]) != p["eGFR_baseline"]:
        issues.append("eGFR does not match creatinine")
    listed = next((x for x in c if x.startswith("CKD")), None)
    if listed != ckd_stage(p["eGFR_baseline"]):
        issues.append(f"CKD listing {listed} vs eGFR {p['eGFR_baseline']}")
    if ("obesity" in c) != (p["BMI"] >= 30):
        issues.append("obesity listing vs BMI")
    if p["HF_Type"] == "HFrEF (ischemic)" and "CAD" not in c:
        issues.append("ischemic cardiomyopathy without CAD")
    if p["HF_Type"] == "HFrEF (non-ischemic)" and c & {"CAD", "prior MI"}:
        issues.append("non-ischemic cardiomyopathy with CAD/MI")

    for label, meds, gfr, cr, weight in [("home", home, p["eGFR_baseline"], p["Creatinine_baseline"], p["Weight_kg"]),
                                         ("discharge", dc, plan["egfr"], plan["cr"], plan["weight"])]:
        if ("atrial fibrillation" in c) != has(meds, "apixaban"):
            issues.append(f"{label}: AF/anticoagulation mismatch")
        if has(meds, "apixaban"):
            right = apixaban_for(p["Age"], weight, cr)
            if right not in meds:
                issues.append(f"{label}: apixaban dose should be {right}")
            if has(meds, "aspirin"):
                issues.append(f"{label}: aspirin with anticoagulant")
        if has(meds, "aspirin") and not c & ASCVD and p["Source"] == "New":
            issues.append(f"{label}: aspirin without ASCVD")
        met = next((m for m in meds if drug(m) == "metformin"), None)
        if met and met != metformin_for(gfr):
            issues.append(f"{label}: {met} with eGFR {gfr}")
        for name, mg in daily_doses(meds).items():
            if name in MAX_DAILY_MG and mg > MAX_DAILY_MG[name]:
                issues.append(f"{label}: {name} {mg:g} mg/day over max")
        raas = [m for m in meds if drug(m) in ("losartan", "lisinopril", "sacubitril-valsartan")]
        if len(raas) > 1:
            issues.append(f"{label}: dual RAAS blockade")
        if has(meds, "spironolactone") and label == "discharge" and (gfr < 30 or plan["k"] > 5.0):
            issues.append("discharge: MRA with eGFR < 30 or K > 5.0")
        if has(meds, "empagliflozin") and gfr < 20:
            issues.append(f"{label}: empagliflozin with eGFR < 20")

    if is_reduced(p["HF_Type"]):
        if not has(dc, "carvedilol", "metoprolol"):
            issues.append("HFrEF discharged without beta-blocker")
        if not has(dc, "losartan", "lisinopril", "sacubitril-valsartan") and not plan["deferred"] and \
                not any(ch.startswith("HELD") for ch in plan["changes"]):
            issues.append("HFrEF without RAAS inhibitor and no documented reason")
        if not has(dc, "spironolactone") and not any("MRA" in d for d in plan["deferred"]) and \
                not any(ch.startswith("HELD: spironolactone") for ch in plan["changes"]):
            issues.append("HFrEF without MRA and no documented reason")
    if plan["egfr"] >= 20 and not has(dc, "empagliflozin") and not any("SGLT2" in d for d in plan["deferred"]):
        issues.append("eligible for SGLT2 inhibitor but not prescribed")
    kcl = any("potassium chloride" in m for m in dc)
    if kcl and plan["k"] >= 4.0:
        issues.append(f"potassium chloride with discharge K {plan['k']}")
    if ("insulin glargine 10 units nightly" in dc) != (p["HbA1c_pct"] >= 9.0 or (p["HbA1c_pct"] >= 8.0 and plan["egfr"] < 30)):
        issues.append("discharge insulin decision vs HbA1c")
    if p["Potassium_mEq_L"] >= 5.5 and plan["k"] > 5.0 and any(drug(m) in ("losartan", "lisinopril", "spironolactone") for m in dc):
        issues.append("RAAS/MRA resumed while K > 5.0")

    if course[0]["k"] != p["Potassium_mEq_L"] or course[0]["cr"] != p["Creatinine_baseline"]:
        issues.append("day-1 labs do not match structured admission labs")
    if max(d["cr"] for d in course) != p["Creatinine_peak"]:
        issues.append("daily creatinine series does not reach the recorded peak")
    net = sum(d["net_L"] for d in course)
    if abs(net - (p["Weight_kg"] - plan["weight"])) > 1.0:
        issues.append(f"net fluid {net:.1f} L vs weight loss {p['Weight_kg'] - plan['weight']:.1f} kg")
    hp = next(t for e in encounters for nt, _, _, t in e["notes"] if nt == "H&P Note")
    gain = int(re.search(r"weight gain of (?:about|approximately|roughly) (\d+) kg", hp).group(1))
    if abs(gain - (p["Weight_kg"] - plan["weight"])) > 1.5:
        issues.append(f"HPI weight gain {gain} kg vs in-hospital weight loss {p['Weight_kg'] - plan['weight']:.1f} kg")
    if "home beta-blocker" in hp and not has(home, "carvedilol", "metoprolol"):
        issues.append("H&P continues a beta-blocker the patient is not on")
    if plan["date"] != admit + timedelta(days=p["LOS_days"]):
        issues.append("discharge date != admit + LOS")
    iv_days = sum(d["iv"] for d in course)
    if iv_days * iv_doses_per_day(p["IV_Loop_Diuretic"]) < 2:
        issues.append("fewer than 2 IV loop doses")

    dates = [e["date"] for e in encounters]
    if dates != sorted(dates):
        issues.append("encounters out of order")
    pre = [e for e in encounters if e["date"] < admit and e["type"] == "Outpatient"]
    if not any((admit - e["date"]).days <= 365 for e in pre):
        issues.append("no outpatient encounter within 12 months before admission")
    if not 2 <= len(encounters) <= 8:
        issues.append("encounter count outside 2-8")
    for e in encounters:
        for note_type, _, _, text in e["notes"]:
            if p["Sex"] == "F" and re.search(r"\b(he|his|him)\b", text):
                issues.append(f"{note_type}: male pronoun for female patient")
            if p["Sex"] == "M" and re.search(r"\b(she|her)\b", text):
                issues.append(f"{note_type}: female pronoun for male patient")
    for e in encounters:
        for note_type, _, _, text in e["notes"]:
            if note_type == "Nursing Note":
                for m in re.finditer(r"weight (?:this morning )?(\d+\.\d) kg", text):
                    if not any(fmt(d["weight"]) == m.group(1) for d in course) and m.group(1) not in (fmt(plan["weight"]), fmt(p["Weight_kg"])):
                        issues.append(f"nursing weight {m.group(1)} not in the daily series")
            if note_type == "Procedure Note" and f"LVEF of {p['EF_pct']}%" not in text:
                issues.append("echo procedure note EF mismatch")
            if note_type == "Patient Instructions" and e["type"] == "Inpatient" and not all(m in text for m in dc):
                issues.append("patient instructions missing a discharge medication")
    dsum = next(t for e in encounters for nt, _, _, t in e["notes"] if nt == "Discharge Summary")
    if not all(m in dsum for m in dc):
        issues.append("discharge summary missing a discharge medication")
    return issues


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def cohort_summary(n_sample: int, n_new: int, rng: random.Random) -> pd.DataFrame:
    start = 723360
    steps = [("Exclusion: <2 IV loop diuretic doses", 138626), ("Exclusion: LOS <24h", 10484),
             ("Exclusion: no outpatient encounter within 12 mo", 134533),
             ("Exclusion: no baseline renal function", 148121), ("Exclusion: ESRD/dialysis", 18944),
             ("Exclusion: LVAD/OHT", 9979)]
    rows = [("Inpatient encounters 2015-2022 with HF primary dx (starting)", start)] + steps
    rows.append(("Eligible encounters after exclusions", start - sum(n for _, n in steps)))
    rows.append(("Synthetic patients from original sample", n_sample))
    rows.append(("Synthetic patients added (v2)", n_new))
    rows.append(("FINAL SYNTHETIC COHORT", n_sample + n_new))
    return pd.DataFrame(rows, columns=["Metric", "N"])


DATA_DICTIONARY = [
    ("Patients", "Patient_ID ... Final_Cohort", "Same columns as the original sample (Age = age at admission)."),
    ("Patients", "eGFR_baseline", "CKD-EPI 2021 eGFR from baseline creatinine, mL/min/1.73m2."),
    ("Patients", "Height_cm", "Derived from weight and BMI."),
    ("Patients", "Hemoglobin_g_dL / Sodium_mEq_L", "Admission values."),
    ("Patients", "Allergies / Smoking_Status / Precipitant", "As documented in the admission H&P."),
    ("Patients", "Discharge_*", "Discharge date, weight, creatinine, eGFR, potassium and full medication list."),
    ("Patients", "Num_Encounters / Num_Notes", "Encounters (visits) and notes for the patient."),
    ("Patients", "Source", "Original sample (corrected) or New."),
    ("Encounters_Notes", "Encounter_ID", "One ID per visit; an inpatient stay holds ED, H&P, progress, nursing, procedure, "
     "consult (Assessment & Plan), discharge and patient-instruction notes."),
    ("Encounters_Notes", "Encounter_Type", "Outpatient, Inpatient, Telephone, Patient Portal or Documentation."),
    ("Encounters_Notes", "Note_Type", "ED Note, H&P Note, Progress Note, Nursing Note, Procedure Note, Assessment & Plan Note, "
     "Discharge Summary, Patient Instructions, Outpatient PCP Visit, Cardiology Follow-up, Cardiology Clinic Visit, "
     "Endocrinology Visit, Letter, Telephone Encounter, Communication Body, NULL (uncategorized documents)."),
    ("Encounters_Notes", "Note_Text", "Unstructured free text; each note carries the patient name, MRN, patient ID and "
     "encounter ID in varying informal formats."),
    ("Encounters_Notes", "Encounter_Date / Note_Date", "Date of service for the note (each hospital day has its own "
     "date) / date the note was written."),
    ("Encounters_Notes", "Admission_Date / Discharge_Date", "First and last day of the hospital stay; blank for "
     "outpatient, telephone, portal and documentation encounters."),
    ("Encounters_Notes", "Note_ID / Author_Service", "Unique note ID and the authoring service (role only)."),
    ("Corrections", "", "Every change made to an original sample patient, with the clinical reason."),
    ("Validation", "", "Result of the automated clinical rule checks per patient."),
]


ID_STYLES = [
    "{NAME} | MRN {mrn} | {pid} | Encounter {enc}\n",
    "Patient: {full}, MRN {mrn}, ID {pid}, encounter {enc}.\n",
    "Pt {full} ({pid}), MRN# {mrn}, enc {enc} -- ",
    "{full} - DOB {dob} - MRN {mrn} - Pt ID {pid} - Enc# {enc}\n",
    "Re: {full} (MRN {mrn}; patient ID {pid}; encounter {enc}). ",
    "{NAME}, MRN {mrn} / {pid} / {enc}: ",
]


def id_line(p: dict, enc: str, rng: random.Random) -> str:
    last, first = [s.strip() for s in p["Name"].split(",")]
    return rng.choice(ID_STYLES).format(NAME=p["Name"].upper(), full=f"{first.title()} {last.title()}",
                                        mrn=p["MRN"], pid=p["Patient_ID"], enc=enc, dob=p["DOB"])


def main():
    parser = argparse.ArgumentParser(description="Synthetic HF + T2DM cohort v2 (sample + new patients).")
    parser.add_argument("--new", type=int, default=20, help="number of new patients to add (default 20)")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    corrections: list[dict] = []
    patients = load_sample(corrections)
    used = {p["MRN"] for p in patients}
    for p in patients:
        p["Allergies"] = rng.choices([a for a, _ in ALLERGIES], [w for _, w in ALLERGIES])[0]
    start_id = len(patients) + 1
    mixes = plan_new_mix(patients, args.new, rng)
    for i, mix in zip(range(start_id, start_id + args.new), mixes):
        p = new_patient(i, rng, used, mix)
        p["Allergies"] = rng.choices([a for a, _ in ALLERGIES], [w for _, w in ALLERGIES])[0]
        patients.append(p)

    rows, notes_rows, validation = [], [], []
    enc_id, note_id = 5001, 1
    for p in patients:
        encounters, plan, course = build_encounters(p, rng)
        issues = rule_check(p, plan, course, encounters)
        n_notes = sum(len(e["notes"]) for e in encounters)
        for e in encounters:
            inpatient = e["type"] == "Inpatient"
            last_day = max(when for _, _, when, _ in e["notes"])
            for note_type, author, when, text in e["notes"]:
                notes_rows.append({
                    "Patient_ID": p["Patient_ID"], "MRN": p["MRN"], "Encounter_ID": f"ENC-{enc_id}",
                    # Date of service: each hospital day carries its own date.
                    "Encounter_Date": when.isoformat(), "Note_Date": when.isoformat(),
                    "Admission_Date": e["date"].isoformat() if inpatient else "",
                    "Discharge_Date": last_day.isoformat() if inpatient else "",
                    "Note_Type": note_type,
                    "Note_Text": id_line(p, f"ENC-{enc_id}", rng) + re.sub(r"[ ]{2,}", " ", text).replace(" \n", "\n"),
                    "Encounter_Type": e["type"], "Note_ID": f"NOTE-{note_id:06d}", "Author_Service": author,
                })
                note_id += 1
            enc_id += 1
        row = {k: v for k, v in p.items() if not k.startswith("_")}
        row.update({
            "Height_cm": round((p["Weight_kg"] / p["BMI"]) ** 0.5 * 100),
            "Discharge_Date": plan["date"].isoformat(), "Discharge_Weight_kg": plan["weight"],
            "Discharge_Creatinine": plan["cr"], "Discharge_eGFR": plan["egfr"], "Discharge_Potassium": plan["k"],
            "Discharge_Meds": "; ".join(plan["meds"]),
            "Num_Encounters": len(encounters), "Num_Notes": n_notes,
        })
        rows.append(row)
        validation.append({"Patient_ID": p["Patient_ID"], "Source": p["Source"],
                           "Rule_Check": "FAIL" if issues else "PASS", "Issues": "; ".join(issues)})

    first_cols = ["Patient_ID", "MRN", "Name", "DOB", "Age", "Sex", "HF_Type", "EF_pct", "Comorbidities", "Home_Meds",
                  "BP_mmHg", "HR_bpm", "RR_bpm", "SpO2", "Temp_F", "Weight_kg", "BMI", "Creatinine_baseline",
                  "Creatinine_peak", "BNP_pg_mL", "Glucose_mg_dL", "HbA1c_pct", "Potassium_mEq_L", "IV_Loop_Diuretic",
                  "LOS_days", "Admit_Date", "Outpatient_within_12mo", "ESRD_Dialysis", "LVAD_OHT", "IV_loop_doses_geq2",
                  "LOS_geq_24h", "Baseline_renal_function", "Final_Cohort"]
    extra_cols = ["eGFR_baseline", "Height_cm", "Hemoglobin_g_dL", "Sodium_mEq_L", "Allergies", "Smoking_Status",
                  "Precipitant", "Discharge_Date", "Discharge_Weight_kg", "Discharge_Creatinine", "Discharge_eGFR",
                  "Discharge_Potassium", "Discharge_Meds", "Num_Encounters", "Num_Notes", "Source"]
    patients_df = pd.DataFrame(rows)[first_cols + extra_cols]
    note_cols = ["Patient_ID", "MRN", "Encounter_ID", "Encounter_Date", "Admission_Date", "Discharge_Date",
                 "Note_Type", "Note_Text", "Encounter_Type", "Note_ID", "Note_Date", "Author_Service"]
    sheets = {
        "Patients": patients_df,
        "Encounters_Notes": pd.DataFrame(notes_rows)[note_cols],
        "Cohort_Summary": cohort_summary(len(patients) - args.new, args.new, rng),
        "Validation": pd.DataFrame(validation),
        "Corrections": pd.DataFrame(corrections, columns=["Patient_ID", "Field", "Original", "Corrected", "Reason"]),
        "Data_Dictionary": pd.DataFrame(DATA_DICTIONARY, columns=["Sheet", "Column", "Description"]),
    }

    out = args.out or HERE / f"synthetic_hf_cohort_{len(patients)}patients_v2.xlsx"
    try:
        writer = pd.ExcelWriter(out, engine="openpyxl")
    except PermissionError:
        out = out.with_name(f"{out.stem}_{time.strftime('%Y%m%d_%H%M%S')}{out.suffix}")
        print(f"Output file is locked (open in Excel?); writing to {out.name} instead.")
        writer = pd.ExcelWriter(out, engine="openpyxl")
    with writer:
        for name, df in sheets.items():
            df.to_excel(writer, sheet_name=name, index=False)

    print(f"Wrote {out}")
    for name, df in sheets.items():
        print(f"  {name}: {df.shape[0]} rows x {df.shape[1]} cols")
    v = sheets["Validation"]
    print("Validation:", v.Rule_Check.value_counts().to_dict())
    for _, r in v[v.Rule_Check == "FAIL"].iterrows():
        print(f"  {r.Patient_ID}: {r.Issues}")


if __name__ == "__main__":
    main()
