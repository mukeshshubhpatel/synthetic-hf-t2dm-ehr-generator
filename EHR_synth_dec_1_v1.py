"""
Synthetic heart-failure (HF) + T2DM EHR cohort generator.

Produces a workbook with the same layout as synthetic_hf_cohort_50patients.xlsx:
  - Patients          : one row per patient (demographics, vitals, labs, cohort flags)
  - Encounters_Notes  : six notes per patient (PCP visit, ED, H&P, progress,
                        discharge, cardiology follow-up)
  - Cohort_Summary    : inclusion/exclusion waterfall
  - Validation        : per-patient verification results

All data is fictional. Values are kept internally consistent (EF matches HF type,
BMI matches weight/height, CKD stage matches creatinine, apixaban only with AF,
potassium supplement only when K is low, etc.).

Verification has two layers:
  1. Deterministic clinical rules (always on). A patient that fails is regenerated.
  2. Optional local LLM review through Ollama (--llm). The model answers a
     clinical checklist per patient; flags are recorded for human review, and
     with --strict a flagged patient is regenerated too. Small local models miss
     real errors and invent false ones, so run --selftest to measure a model
     before trusting it.

Run with:
  python EHR_synth_dec_1_v1.py [--n 50] [--seed 42] [--out FILE.xlsx]
  python EHR_synth_dec_1_v1.py --llm [--model qwen2.5:3b] [--strict] [--llm-max 10]
  python EHR_synth_dec_1_v1.py --selftest [--model qwen2.5:3b]
"""
from __future__ import annotations

import argparse
import json
import random
import re
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

LAST_NAMES = [
    "SMITH", "JOHNSON", "WILLIAMS", "BROWN", "JONES", "GARCIA", "MILLER", "DAVIS",
    "RODRIGUEZ", "MARTINEZ", "HERNANDEZ", "LOPEZ", "GONZALEZ", "WILSON", "ANDERSON",
    "THOMAS", "TAYLOR", "MOORE", "JACKSON", "MARTIN", "LEE", "PEREZ", "THOMPSON",
    "WHITE", "HARRIS", "SANCHEZ", "CLARK", "RAMIREZ", "LEWIS", "ROBINSON", "WALKER",
    "YOUNG", "ALLEN", "KING", "WRIGHT", "SCOTT", "TORRES", "NGUYEN", "HILL", "FLORES",
    "GREEN", "ADAMS", "NELSON", "BAKER", "HALL", "RIVERA", "CAMPBELL", "MITCHELL",
    "CARTER", "ROBERTS", "PHILLIPS", "EVANS", "TURNER", "DIAZ", "PARKER", "COLLINS",
    "EDWARDS", "STEWART", "MORRIS", "MURPHY", "COOK", "ROGERS", "MORGAN", "PETERSON",
    "COOPER", "REED", "BAILEY", "BELL", "KIM", "JAMES", "DELGADO", "PATEL", "SHAH",
]
FIRST_NAMES = {
    "M": ["James", "Robert", "John", "Michael", "David", "William", "Richard", "Joseph",
          "Thomas", "Charles", "Daniel", "Matthew", "Anthony", "Mark", "Donald", "Steven",
          "Paul", "Andrew", "Kenneth", "George", "Edward", "Ronald", "Raymond", "Carlos"],
    "F": ["Mary", "Patricia", "Jennifer", "Linda", "Barbara", "Elizabeth", "Susan",
          "Jessica", "Sarah", "Karen", "Nancy", "Lisa", "Betty", "Margaret", "Sandra",
          "Dorothy", "Maria", "Carol", "Ruth", "Sharon", "Michelle", "Laura", "Donna", "Gloria"],
}

# HF type -> (EF range, relative frequency)
HF_TYPES = {
    "HFrEF (ischemic)": ((20, 35), 0.20),
    "HFrEF (non-ischemic)": ((20, 40), 0.24),
    "HFmrEF": ((41, 49), 0.34),
    "HFpEF": ((50, 65), 0.22),
}

IV_LOOP_REGIMENS = [
    "furosemide 60 mg IV q8h",
    "furosemide 80 mg IV q12h",
    "furosemide 100 mg IV q12h",
    "furosemide 120 mg IV q12h",
]

CHIEF_COMPLAINTS = [
    "worsening dyspnea", "shortness of breath", "can't breathe lying down",
    "leg swelling and weight gain", "dyspnea on exertion",
]

# Precipitant sentence + the matching discharge intervention
PRECIPITANTS = [
    ("Reports poor adherence to the diuretic due to medication cost and transportation issues.",
     "Med assistance program enrollment completed for diuretic cost."),
    ("Ran out of furosemide approximately two weeks prior to admission and did not refill the prescription.",
     "Pharmacy refill synchronization arranged; 90-day supply prescribed."),
    ("Non-adherent with home medications over the past month; ran out of furosemide.",
     "Medication reconciliation and adherence counseling completed; pill organizer provided."),
    ("Stopped taking furosemide after feeling dizzy; did not inform {pos} physician.",
     "Counseled on orthostatic precautions; diuretic plan reviewed with patient."),
    ("Dietary indiscretion with high sodium intake over the past week, including canned soups and restaurant meals.",
     "Dietitian consult completed; 2 g sodium diet education provided."),
    ("Admits to poor dietary sodium restriction over the holidays.",
     "Dietitian consult completed; 2 g sodium diet education provided."),
    ("{Family} reports increased salt intake recently, including processed and frozen foods.",
     "Dietitian consult completed with patient and family; low-sodium meal planning reviewed."),
]

SPO2_OPTIONS = ["91% on 2 L NC", "92% on 2 L NC", "94% on 2 L NC", "96% RA", "97% RA"]


def ckd_stage(creatinine: float) -> str | None:
    """Rough CKD stage from baseline creatinine (no ESRD: excluded from cohort)."""
    if creatinine >= 2.0:
        return "CKD 4"
    if creatinine >= 1.6:
        return "CKD 3b"
    if creatinine >= 1.3:
        return "CKD 3a"
    return None


def make_patient(i: int, rng: random.Random, used_mrns: set[int]) -> dict:
    sex = rng.choice(["M", "F"])
    name = f"{rng.choice(LAST_NAMES)}, {rng.choice(FIRST_NAMES[sex])}"

    mrn = rng.randint(1_000_000, 9_999_999)
    while mrn in used_mrns:
        mrn = rng.randint(1_000_000, 9_999_999)
    used_mrns.add(mrn)

    admit = date(2015, 1, 1) + timedelta(days=rng.randint(60, (date(2022, 12, 31) - date(2015, 3, 1)).days))
    age = rng.randint(50, 80)
    dob = date(admit.year - age, rng.randint(1, 12), rng.randint(1, 28))
    if (dob.month, dob.day) > (admit.month, admit.day):
        age -= 1

    hf_type = rng.choices(list(HF_TYPES), weights=[w for _, w in HF_TYPES.values()])[0]
    ef = rng.randint(*HF_TYPES[hf_type][0])
    reduced_ef = hf_type.startswith("HFrEF") or hf_type == "HFmrEF"

    height_m = rng.uniform(1.62, 1.85) if sex == "M" else rng.uniform(1.50, 1.72)
    weight = rng.randint(60, 125)
    bmi = round(weight / height_m**2, 1)

    cr_base = round(rng.uniform(0.8, 2.1), 1)
    cr_peak = round(cr_base + rng.uniform(0.2, 0.8), 1)
    afib = rng.random() < 0.25

    comorbidities = ["T2DM", "HTN"]
    if bmi >= 30:
        comorbidities.append("obesity")
    stage = ckd_stage(cr_base)
    if stage:
        comorbidities.append(stage)
    if afib:
        comorbidities.append("atrial fibrillation")
    for extra, p in [("anemia", 0.35), ("dyslipidemia", 0.5), ("PAD", 0.15), ("COPD", 0.15)]:
        if rng.random() < p:
            comorbidities.append(extra)

    meds = ["furosemide 40 mg daily", "atorvastatin 40 mg nightly", "aspirin 81 mg daily"]
    # Metformin is dose-reduced when renal function is impaired.
    meds.append("metformin 500 mg BID" if cr_base >= 1.6 else "metformin 1000 mg BID")
    meds.append(rng.choice(["losartan 50 mg daily", "lisinopril 20 mg daily", "amlodipine 10 mg daily"]))
    if reduced_ef or rng.random() < 0.3:
        meds.append("carvedilol 12.5 mg BID")
    if afib:
        meds.append("apixaban 5 mg BID")

    hba1c = round(rng.uniform(7.0, 10.0), 1)
    return {
        "Patient_ID": f"PT-{i:04d}",
        "MRN": mrn,
        "Name": name,
        "DOB": dob.isoformat(),
        "Age": age,
        "Sex": sex,
        "HF_Type": hf_type,
        "EF_pct": ef,
        "Comorbidities": ", ".join(comorbidities),
        "Home_Meds": "; ".join(meds),
        "BP_mmHg": f"{rng.randint(130, 180)}/{rng.randint(80, 100)}",
        "HR_bpm": rng.randint(70, 110),
        "RR_bpm": rng.randint(16, 28),
        "SpO2": rng.choice(SPO2_OPTIONS),
        "Temp_F": round(rng.uniform(98.0, 99.4), 1),
        "Weight_kg": weight,
        "BMI": bmi,
        "Creatinine_baseline": cr_base,
        "Creatinine_peak": cr_peak,
        "BNP_pg_mL": rng.randint(600, 2800),
        "Glucose_mg_dL": rng.randint(140, 320),
        "HbA1c_pct": hba1c,
        "Potassium_mEq_L": round(rng.uniform(3.5, 5.6), 1),
        "IV_Loop_Diuretic": rng.choice(IV_LOOP_REGIMENS),
        "LOS_days": rng.randint(3, 9),
        "Admit_Date": admit.isoformat(),
        # Inclusion/exclusion criteria (every generated patient meets them).
        "Outpatient_within_12mo": "Yes",
        "ESRD_Dialysis": "No",
        "LVAD_OHT": "No",
        "IV_loop_doses_geq2": "Yes",
        "LOS_geq_24h": "Yes",
        "Baseline_renal_function": "Yes",
        "Final_Cohort": "Yes",
        # Note-only attributes (dropped before writing the Patients sheet).
        "_dm_dx_year": admit.year - rng.randint(5, 20),
        "_complaint": rng.choice(CHIEF_COMPLAINTS),
        "_precipitant": rng.randrange(len(PRECIPITANTS)),
    }


def make_notes(p: dict, rng: random.Random) -> list[tuple[int, str, str]]:
    """Return (day offset from admit, note type, note text) for one patient."""
    sex_word = "M" if p["Sex"] == "M" else "F"
    pos = "his" if p["Sex"] == "M" else "her"
    family = rng.choice(["Wife" if p["Sex"] == "M" else "Husband", "Daughter", "Son"])
    precip, dc_action = PRECIPITANTS[p["_precipitant"]]
    precip = precip.format(pos=pos, Family=family)

    comorbid = p["Comorbidities"].split(", ")
    has_ckd = any(c.startswith("CKD") for c in comorbid)
    hx = "T2DM, HTN, and CKD" if has_ckd else "T2DM and HTN"
    dx_list = "Acute decompensated heart failure; T2DM; HTN" + ("; CKD" if has_ckd else "")
    bp, hr, k = p["BP_mmHg"], p["HR_bpm"], p["Potassium_mEq_L"]
    cr_b, cr_pk = p["Creatinine_baseline"], p["Creatinine_peak"]
    cr_mid = round((cr_b + cr_pk) / 2, 1)
    vitals = f"T {p['Temp_F']}, HR {hr}, BP {bp}, RR {p['RR_bpm']}, SpO2 {p['SpO2']}"
    iv = p["IV_Loop_Diuretic"]
    net_neg = rng.randint(3, 6)
    wt_loss = rng.randint(2, 6)
    k_dc = round(rng.uniform(3.6, 4.8), 1)

    dc_additions = []
    if k_dc < 4.0:
        dc_additions.append("potassium chloride 20 mEq daily x7 days")
    if p["HbA1c_pct"] >= 8.5:
        dc_additions.append("insulin glargine 10 units nightly added")
    home_meds = p["Home_Meds"].split("; ")
    if cr_pk >= 1.6:
        home_meds = [m for m in home_meds if not m.startswith("metformin")]
        dc_additions.append("metformin held until renal function rechecked")
    dc_meds = "; ".join(home_meds + dc_additions)

    pcp = (
        f"{p['Age']}{sex_word.lower()}. with {p['HF_Type']}, T2DM, and HTN seen for routine follow-up. "
        f"Reports stable symptoms at baseline. Home glucose readings mostly 140-190. Denies chest pain. "
        f"Meds: {p['Home_Meds']}. Vitals: BP {bp}, HR {hr}. HbA1c {p['HbA1c_pct']}%, Cr {cr_b} (baseline). "
        f"Plan: continue current regimen, follow-up 3 months."
    )
    ed = (
        f"{p['Age']}{sex_word.lower()}. with history of {p['HF_Type']}, {hx} presents via EMS with "
        f"{p['_complaint']}. {precip} Vitals: {vitals}. Exam: JVP elevated, bilateral crackles, S3 gallop, "
        f"+2 pitting edema. Labs: BNP {p['BNP_pg_mL']}, Cr {cr_b} (baseline), K {k}, glucose {p['Glucose_mg_dL']}. "
        f"CXR: pulmonary vascular congestion with bilateral pleural effusions. Treated with {iv} with good "
        f"urine output. Admitted to telemetry."
    )
    hp = (
        f'Chief Complaint: "{p["_complaint"]}."\n\n'
        f"HPI: {p['Age']}-year-old {sex_word} with {p['HF_Type']} (EF {p['EF_pct']}%), T2DM (diagnosed "
        f"{p['_dm_dx_year']}), HTN{', and CKD' if has_ckd else ''} presents with {p['_complaint']} progressing "
        f"over the past week. {precip} Last outpatient visit within the past 12 months. Denies fever, chest pain.\n\n"
        f"PMH: {p['HF_Type']}; {'; '.join(comorbid)}.\n\n"
        f"Meds: {p['Home_Meds']}. Allergies: NKDA.\n\n"
        f"Vitals: {vitals}. Weight {p['Weight_kg']} kg.\n\n"
        f"Labs: Cr {cr_b} (baseline documented), K {k}, BNP {p['BNP_pg_mL']}, glucose {p['Glucose_mg_dL']}, "
        f"HbA1c {p['HbA1c_pct']}%. Troponin negative x2.\n\n"
        f"Assessment/Plan: Acute decompensated heart failure. {iv}, strict I/O, daily weights, 2 g sodium diet. "
        f"Hold metformin during acute illness. GDMT continued as tolerated. Code status: full code."
    )
    progress = (
        f"Hospital day 3. Patient reports marked improvement in dyspnea, now sleeping flat. "
        f"Net negative approximately {max(net_neg - 1, 2)} L. Weight trending down. Cr {cr_mid}, K {round(k - 0.3, 1)}. "
        f"Continuing IV diuresis; plan transition to PO furosemide when euvolemic. "
        f"Plan: monitor BMP daily, advance diet, anticipate discharge within 48 hours if trends continue."
    )
    discharge = (
        f"Hospital course: Admitted {p['Admit_Date']} with acute decompensated heart failure. Diuresed with "
        f"{iv}, net negative {net_neg} L. Cr peaked {cr_pk}, improved to {cr_b} at discharge. "
        f"Discharge K {k_dc}. Weight down {wt_loss} kg. {dc_action}\n\n"
        f"Discharge Dx: {dx_list}.\n\n"
        f"Discharge meds: {dc_meds}.\n\n"
        f"Follow-up: Cardiology 2 weeks, PCP 2 weeks, BMP in 1 week. Return precautions reviewed."
    )
    cards = (
        f"Post-discharge follow-up. Patient doing well, no orthopnea, ambulating. Weight stable. "
        f"BMP: Cr {cr_b} (back to baseline), K {round(rng.uniform(3.9, 4.8), 1)}. Meds reviewed and continued. "
        f"Echo in 6 months. Cardiac rehab referral placed. Return precautions reviewed with patient and family; "
        f"verbalized understanding."
    )
    los = p["LOS_days"]
    return [
        (-45, "Outpatient PCP Visit", pcp),
        (0, "ED Note", ed),
        (0, "Admission H&P", hp),
        (2, "Progress Note", progress),
        (los, "Discharge Summary", discharge),
        (los + 14, "Cardiology Follow-up", cards),
    ]


def make_cohort_summary(n_final: int, rng: random.Random) -> pd.DataFrame:
    """Attrition waterfall whose counts add up: start - exclusions = eligible."""
    start = rng.randint(650_000, 750_000)
    fractions = [
        ("Exclusion: <2 IV loop diuretic doses", 0.19),
        ("Exclusion: LOS <24h", 0.015),
        ("Exclusion: no outpatient encounter within 12 mo", 0.19),
        ("Exclusion: no baseline renal function", 0.20),
        ("Exclusion: ESRD/dialysis", 0.026),
        ("Exclusion: LVAD/OHT", 0.014),
    ]
    rows = [("Inpatient encounters 2015-2022 with HF primary dx (starting)", start)]
    remaining = start
    for label, frac in fractions:
        excluded = int(remaining * frac * rng.uniform(0.9, 1.1))
        rows.append((label, excluded))
        remaining -= excluded
    rows.append(("Eligible encounters after exclusions", remaining))
    rows.append(("FINAL SYNTHETIC COHORT (random sample)", n_final))
    return pd.DataFrame(rows, columns=["Metric", "N"])


# ---------------------------------------------------------------------------
# Layer 1: deterministic clinical rule checks
# ---------------------------------------------------------------------------

def _note(notes: list[tuple[int, str, str]], note_type: str) -> str:
    return next(text for _, t, text in notes if t == note_type)


def _discharge_meds(discharge: str) -> str:
    m = re.search(r"Discharge meds: (.*?)\.\n", discharge)
    return m.group(1) if m else ""


FREQ_PER_DAY = {"daily": 1, "nightly": 1, "bid": 2, "tid": 3, "qid": 4}

# Usual maximum adult daily oral doses (mg) for drugs the generator uses.
MAX_DAILY_MG = {
    "furosemide": 600, "atorvastatin": 80, "aspirin": 325, "metformin": 2550,
    "losartan": 100, "lisinopril": 80, "amlodipine": 10, "carvedilol": 100, "apixaban": 20,
}

# Clinical EF definitions (the generator samples narrower ranges inside these).
EF_DEFINITION = {"HFrEF": (0, 40), "HFmrEF": (41, 49), "HFpEF": (50, 100)}


def _daily_doses(med_list: str) -> dict[str, float]:
    """'carvedilol 12.5 mg BID; ...' -> {'carvedilol': 25.0, ...}"""
    doses = {}
    for m in re.finditer(r"([a-z]+) (\d+(?:\.\d+)?) mg (\w+)", med_list.lower()):
        drug, mg, freq = m.group(1), float(m.group(2)), m.group(3)
        doses[drug] = mg * FREQ_PER_DAY.get(freq, 1)
    return doses


def rule_check(p: dict, notes: list[tuple[int, str, str]]) -> list[str]:
    """Return a list of clinical/consistency problems (empty list = pass)."""
    issues = []
    comorbid = p["Comorbidities"].split(", ")
    meds = p["Home_Meds"]
    discharge = _note(notes, "Discharge Summary")
    dc_meds = _discharge_meds(discharge)

    lo, hi = EF_DEFINITION[p["HF_Type"].split()[0]]
    if not lo <= p["EF_pct"] <= hi:
        issues.append(f"EF {p['EF_pct']}% does not fit {p['HF_Type']} ({lo}-{hi}%)")

    for drug, mg in _daily_doses(meds).items():
        if drug in MAX_DAILY_MG and mg > MAX_DAILY_MG[drug]:
            issues.append(f"{drug} {mg:g} mg/day exceeds usual max {MAX_DAILY_MG[drug]} mg/day")

    has_af = "atrial fibrillation" in comorbid
    on_apixaban = "apixaban" in meds
    if on_apixaban and not has_af:
        issues.append("apixaban without a documented indication (no atrial fibrillation)")
    if has_af and not on_apixaban:
        issues.append("atrial fibrillation without anticoagulation")

    expected_ckd = ckd_stage(p["Creatinine_baseline"])
    listed_ckd = next((c for c in comorbid if c.startswith("CKD")), None)
    if listed_ckd != expected_ckd:
        issues.append(f"CKD listed as {listed_ckd} but baseline Cr {p['Creatinine_baseline']} implies {expected_ckd}")

    if not 15 <= p["BMI"] <= 60:
        issues.append(f"implausible BMI {p['BMI']}")
    if ("obesity" in comorbid) != (p["BMI"] >= 30):
        issues.append(f"obesity listing does not match BMI {p['BMI']}")

    if p["Creatinine_peak"] <= p["Creatinine_baseline"]:
        issues.append("peak creatinine is not above baseline")

    dob, admit = date.fromisoformat(p["DOB"]), date.fromisoformat(p["Admit_Date"])
    age = admit.year - dob.year - ((admit.month, admit.day) < (dob.month, dob.day))
    if age != p["Age"]:
        issues.append(f"Age {p['Age']} does not match DOB {p['DOB']} at admission ({age})")

    if p["Creatinine_baseline"] >= 1.6 and "metformin 1000 mg" in meds:
        issues.append(f"full-dose metformin with baseline Cr {p['Creatinine_baseline']}")

    k_match = re.search(r"Discharge K (\d+(?:\.\d+)?)", discharge)
    dc_k = float(k_match.group(1)) if k_match else None
    if "potassium chloride" in dc_meds and (dc_k is None or dc_k >= 4.0):
        issues.append(f"potassium supplement prescribed with discharge K {dc_k}")

    if "metformin held" in dc_meds and re.search(r"metformin \d+ mg", dc_meds):
        issues.append("metformin listed as both held and continued at discharge")
    if p["Creatinine_peak"] >= 1.6 and "metformin held" not in dc_meds:
        issues.append(f"metformin continued at discharge despite peak Cr {p['Creatinine_peak']}")

    if ("insulin glargine" in dc_meds) != (p["HbA1c_pct"] >= 8.5):
        issues.append(f"insulin glargine decision does not match HbA1c {p['HbA1c_pct']}%")

    if p["BP_mmHg"] not in _note(notes, "ED Note"):
        issues.append("ED note vitals do not match structured BP")

    offsets = [o for o, _, _ in notes]
    if offsets != sorted(offsets):
        issues.append("encounter dates are out of order")
    return issues


# ---------------------------------------------------------------------------
# Layer 2: local LLM review through Ollama
# ---------------------------------------------------------------------------

LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "medications": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "drug": {"type": "string"},
                    "usual_max_daily_dose_mg": {"type": "number"},
                },
                "required": ["drug", "usual_max_daily_dose_mg"],
            },
        },
    },
    "required": ["medications"],
}

LLM_SYSTEM = (
    "You are a clinical pharmacist. For every drug in the list, state the usual maximum adult "
    "daily oral dose in mg from standard prescribing references. Give only the reference maximum; "
    "do not judge any patient."
)

# Small models misstate some reference maxima by up to ~2x (e.g. apixaban), so only flag
# doses well above the model's figure. This still catches gross errors such as a 10x dose.
LLM_DOSE_MARGIN = 2.0


class OllamaReviewer:
    def __init__(self, model: str, url: str = "http://localhost:11434", timeout: int = 600):
        import requests  # only needed when the LLM layer is used

        self.requests = requests
        self.model, self.url, self.timeout = model, url.rstrip("/"), timeout

    def check_available(self) -> str | None:
        """Return an error message, or None if Ollama is up and the model is installed."""
        try:
            tags = self.requests.get(f"{self.url}/api/tags", timeout=10).json()
        except Exception as e:
            return f"Ollama is not reachable at {self.url} ({e}). Start it with: ollama serve"
        names = {m["name"] for m in tags.get("models", [])}
        if self.model not in names:
            return f"Model '{self.model}' is not installed. Run: ollama pull {self.model}"
        return None

    def review(self, p: dict, notes: list[tuple[int, str, str]]) -> dict:
        daily = _daily_doses(p["Home_Meds"])
        record = "MEDICATION LIST\n" + "\n".join(f"- {d}" for d in sorted(daily))
        start = time.time()
        try:
            resp = self.requests.post(
                f"{self.url}/api/chat",
                json={
                    "model": self.model,
                    "stream": False,
                    "format": LLM_SCHEMA,
                    "options": {"temperature": 0},
                    "messages": [
                        {"role": "system", "content": LLM_SYSTEM},
                        {"role": "user", "content": record},
                    ],
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            result = json.loads(resp.json()["message"]["content"])
        except Exception as e:
            return {"verdict": "error", "flags": [f"LLM call failed: {e}"], "seconds": round(time.time() - start, 1)}

        # The model supplies reference maxima; the comparison is done here, because small
        # models get numeric comparisons wrong.
        flags = []
        for m in result.get("medications", []):
            drug = str(m.get("drug", "")).lower().split()[0] if m.get("drug") else ""
            ref_max = m.get("usual_max_daily_dose_mg") or 0
            if drug in daily and ref_max > 0 and daily[drug] > LLM_DOSE_MARGIN * ref_max:
                flags.append(f"dose: {drug} {daily[drug]:g} mg/day is over {LLM_DOSE_MARGIN:g}x "
                             f"the model-stated max of {ref_max:g} mg/day")
        return {"verdict": "flagged" if flags else "pass", "flags": flags, "seconds": round(time.time() - start, 1)}


# ---------------------------------------------------------------------------
# Generation with verification
# ---------------------------------------------------------------------------

def generate(
    n: int,
    seed: int,
    reviewer: OllamaReviewer | None = None,
    llm_max: int | None = None,
    strict: bool = False,
    max_attempts: int = 5,
) -> dict[str, pd.DataFrame]:
    rng = random.Random(seed)
    used_mrns: set[int] = set()
    patients, notes_rows, validation = [], [], []
    enc_id = 5001

    for i in range(1, n + 1):
        use_llm = reviewer is not None and (llm_max is None or i <= llm_max)
        for attempt in range(1, max_attempts + 1):
            p = make_patient(i, rng, used_mrns)
            notes = make_notes(p, rng)
            rule_issues = rule_check(p, notes)
            llm = reviewer.review(p, notes) if use_llm and not rule_issues else None
            llm_flagged = llm is not None and llm["verdict"] == "flagged"
            if not rule_issues and not (strict and llm_flagged):
                break

        if rule_issues:
            status = "FAIL (rules)"
        elif llm_flagged:
            status = "PASS rules; LLM flagged - human review"
        else:
            status = "PASS"
        validation.append({
            "Patient_ID": p["Patient_ID"],
            "Attempts": attempt,
            "Rule_Check": "FAIL" if rule_issues else "PASS",
            "Rule_Issues": "; ".join(rule_issues),
            "LLM_Model": reviewer.model if use_llm else "",
            "LLM_Verdict": llm["verdict"] if llm else ("skipped" if use_llm else ""),
            "LLM_Flags": "\n".join(llm["flags"]) if llm else "",
            "LLM_Seconds": llm["seconds"] if llm else None,
            "Final_Status": status,
        })
        if use_llm:
            print(f"  {p['Patient_ID']}: rules {validation[-1]['Rule_Check']}, "
                  f"LLM {validation[-1]['LLM_Verdict']} ({validation[-1]['LLM_Seconds']}s), attempts {attempt}",
                  flush=True)

        patients.append(p)
        admit = date.fromisoformat(p["Admit_Date"])
        for offset, note_type, text in notes:
            notes_rows.append({
                "Patient_ID": p["Patient_ID"],
                "MRN": p["MRN"],
                "Encounter_ID": f"ENC-{enc_id}",
                "Encounter_Date": (admit + timedelta(days=offset)).isoformat(),
                "Note_Type": note_type,
                "Note_Text": text,
            })
            enc_id += 1

    patients_df = pd.DataFrame(patients)
    patients_df = patients_df[[c for c in patients_df.columns if not c.startswith("_")]]
    return {
        "Patients": patients_df,
        "Encounters_Notes": pd.DataFrame(notes_rows),
        "Cohort_Summary": make_cohort_summary(n, rng),
        "Validation": pd.DataFrame(validation),
    }


# ---------------------------------------------------------------------------
# Self-test: plant known errors and see which layer catches them
# ---------------------------------------------------------------------------

def _replace_in_note(notes, note_type, old, new):
    return [(o, t, text.replace(old, new) if t == note_type else text) for o, t, text in notes]


def _seeded_cases(rng: random.Random) -> list[tuple[str, dict, list]]:
    """Build valid patients, then corrupt them one error at a time."""
    used: set[int] = set()

    def fresh(**overrides):
        for _ in range(1000):
            p = make_patient(900, rng, used)
            p.update(overrides)
            notes = make_notes(p, rng)
            if not rule_check(p, notes):
                return p, notes
        raise RuntimeError(f"could not build a valid patient with {overrides}")

    cases = []
    p, notes = fresh()
    cases.append(("clean record A", p, notes))
    p, notes = fresh()
    cases.append(("clean record B", p, notes))

    p, notes = fresh(HF_Type="HFpEF", EF_pct=55)
    p["EF_pct"] = 28
    notes = _replace_in_note(notes, "Admission H&P", "(EF 55%)", "(EF 28%)")
    cases.append(("HFpEF with EF 28%", p, notes))

    p, notes = fresh()
    if "apixaban" not in p["Home_Meds"]:
        p["Home_Meds"] += "; apixaban 5 mg BID"
    p["Comorbidities"] = p["Comorbidities"].replace(", atrial fibrillation", "")
    cases.append(("apixaban without atrial fibrillation", p, make_notes(p, rng)))

    p, notes = fresh()
    dc = _note(notes, "Discharge Summary")
    dc = re.sub(r"Discharge K [\d.]+", "Discharge K 5.4", dc)
    dc = dc.replace("Discharge meds: ", "Discharge meds: potassium chloride 20 mEq daily x7 days; ")
    notes = [(o, t, dc if t == "Discharge Summary" else text) for o, t, text in notes]
    cases.append(("potassium supplement with K 5.4", p, notes))

    p, notes = fresh(Creatinine_baseline=2.1, Creatinine_peak=2.8)
    p["Home_Meds"] = p["Home_Meds"].replace("metformin 500 mg BID", "metformin 1000 mg BID")
    cases.append(("full-dose metformin with Cr 2.1", p, make_notes(p, rng)))

    p, notes = fresh()
    p["Home_Meds"] = p["Home_Meds"].replace("atorvastatin 40 mg nightly", "atorvastatin 400 mg nightly")
    cases.append(("atorvastatin 400 mg (10x dose)", p, make_notes(p, rng)))
    return cases


def selftest(reviewer: OllamaReviewer | None, seed: int) -> None:
    rng = random.Random(seed)
    rows = []
    for label, p, notes in _seeded_cases(rng):
        should_flag = not label.startswith("clean")
        rules = rule_check(p, notes)
        llm = reviewer.review(p, notes) if reviewer else None
        rows.append({
            "case": label,
            "expected": "flag" if should_flag else "pass",
            "rules": "flag" if rules else "pass",
            "llm": (llm["verdict"].replace("flagged", "flag") if llm else "n/a"),
            "llm_s": llm["seconds"] if llm else None,
            "llm_first_flag": (llm["flags"][0][:90] if llm and llm["flags"] else ""),
        })
        print(f"  {label}: rules={rows[-1]['rules']} llm={rows[-1]['llm']}", flush=True)

    df = pd.DataFrame(rows)
    print("\n" + df.to_string(index=False))
    for layer in ["rules", "llm"]:
        if layer == "llm" and not reviewer:
            continue
        caught = ((df.expected == "flag") & (df[layer] == "flag")).sum()
        false_alarm = ((df.expected == "pass") & (df[layer] == "flag")).sum()
        print(f"{layer}: caught {caught}/{(df.expected == 'flag').sum()} planted errors, "
              f"{false_alarm}/{(df.expected == 'pass').sum()} false alarms on clean records")


def main():
    parser = argparse.ArgumentParser(description="Generate a synthetic HF + T2DM EHR cohort.")
    parser.add_argument("--n", type=int, default=50, help="number of patients (default 50)")
    parser.add_argument("--seed", type=int, default=42, help="random seed for reproducibility")
    parser.add_argument("--out", type=Path, default=None, help="output .xlsx path")
    parser.add_argument("--llm", action="store_true", help="also review each patient with a local Ollama model")
    parser.add_argument("--model", default="qwen2.5:3b", help="Ollama model (default qwen2.5:3b)")
    parser.add_argument("--ollama-url", default="http://localhost:11434")
    parser.add_argument("--llm-max", type=int, default=None, help="only LLM-review the first N patients")
    parser.add_argument("--strict", action="store_true", help="regenerate patients the LLM flags")
    parser.add_argument("--selftest", action="store_true", help="measure rules and LLM on planted errors")
    args = parser.parse_args()

    reviewer = None
    if args.llm or args.selftest:
        reviewer = OllamaReviewer(args.model, args.ollama_url)
        problem = reviewer.check_available()
        if problem:
            print(f"WARNING: {problem}\nContinuing with rule checks only.")
            reviewer = None

    if args.selftest:
        selftest(reviewer, args.seed)
        return

    out = args.out or Path(__file__).with_name(f"synthetic_hf_cohort_{args.n}patients_generated.xlsx")
    sheets = generate(args.n, args.seed, reviewer, args.llm_max, args.strict)
    try:
        writer = pd.ExcelWriter(out, engine="openpyxl")
    except PermissionError:
        # Usually the previous output is open in Excel; don't lose a long LLM run over it.
        out = out.with_name(f"{out.stem}_{time.strftime('%Y%m%d_%H%M%S')}{out.suffix}")
        print(f"Output file is locked (open in Excel?); writing to {out.name} instead.")
        writer = pd.ExcelWriter(out, engine="openpyxl")
    with writer:
        for name, df in sheets.items():
            df.to_excel(writer, sheet_name=name, index=False)

    print(f"Wrote {out}")
    for name, df in sheets.items():
        print(f"  {name}: {df.shape[0]} rows x {df.shape[1]} cols")
    print("Validation:", sheets["Validation"]["Final_Status"].value_counts().to_dict())


if __name__ == "__main__":
    main()
