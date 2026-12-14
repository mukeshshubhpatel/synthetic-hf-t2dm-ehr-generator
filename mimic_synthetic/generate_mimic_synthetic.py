"""MIMIC-like synthetic HF + T2DM cohort.

Builds fictional patients with the same clinical engine as
../EHR_synth_dec_1_v2.py (dosing by eGFR, GDMT, daily hospital
course, multi-note encounters, rule checks), but draws demographics, SDOH,
comorbidities, HF subtype, length of stay and admission/discharge pattern from
cohort-level MIMIC-IV percentages in mimic_targets.json (made by
profile_mimic_targets.py). No MIMIC record is copied: only aggregate shares are used.

Usage:
    python generate_mimic_synthetic.py --n 5 --seed 11
    python generate_mimic_synthetic.py --n 50 --seed 11 --out mimic_synthetic_50patients.xlsx
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # the v2 engine lives in the parent folder
import EHR_synth_dec_1_v2 as g  # noqa: E402  (clinical engine)
import readmissions as ra  # noqa: E402
import note_style as ns  # noqa: E402
from EHR_synth_dec_1_v1 import FIRST_NAMES, LAST_NAMES  # noqa: E402

TARGETS_FILE = HERE / "mimic_targets.json"

# ---------------------------------------------------------------------------
# Names that fit the patient's background (all fictional combinations)
# ---------------------------------------------------------------------------
NAMES = {
    "default": ([n.title() for n in LAST_NAMES if n not in {"GARCIA", "RODRIGUEZ", "MARTINEZ", "HERNANDEZ", "LOPEZ",
                 "GONZALEZ", "PEREZ", "SANCHEZ", "RAMIREZ", "TORRES", "NGUYEN", "FLORES", "RIVERA", "DIAZ", "KIM",
                 "DELGADO", "PATEL", "SHAH", "LEE"}],
                {s: [f for f in fs if f not in {"Carlos", "Maria"}] for s, fs in FIRST_NAMES.items()}),
    "russian": (["Ivanov", "Petrov", "Smirnov", "Kuznetsov", "Volkov", "Sokolov", "Morozov", "Popov", "Lebedev", "Orlov"],
                {"M": ["Vladimir", "Sergei", "Nikolai", "Boris", "Mikhail", "Yuri", "Anatoly", "Igor"],
                 "F": ["Olga", "Tatiana", "Svetlana", "Galina", "Lyudmila", "Natalia", "Irina", "Valentina"]}),
    "black": (["Washington", "Jefferson", "Banks", "Coleman", "Brooks", "Hayes", "Dorsey", "Mitchell", "Grant", "Simmons"],
              {"M": ["Willie", "Curtis", "Leroy", "Darnell", "Reginald", "Otis", "Clarence", "Marcus"],
               "F": ["Gloria", "Bernice", "Loretta", "Yvonne", "Denise", "Gwendolyn", "Hattie", "Vernice"]}),
    "haitian": (["Jean-Baptiste", "Pierre", "Joseph", "Charles", "Louis", "Toussaint", "Dorvil", "Exantus"],
                {"M": ["Jean", "Wilner", "Fritz", "Rony", "Jacques", "Emmanuel"],
                 "F": ["Marie", "Rose", "Nadège", "Yolande", "Claudette", "Mireille"]}),
    "capeverdean": (["Andrade", "Barbosa", "Lopes", "Fernandes", "Gomes", "Tavares", "Monteiro", "Semedo"],
                    {"M": ["Manuel", "António", "Domingos", "Joaquim", "Armando", "Daniel"],
                     "F": ["Maria", "Fátima", "Celeste", "Isabel", "Graça", "Lurdes"]}),
    "hispanic": (["Rivera", "Rodríguez", "Santiago", "Ortiz", "Colón", "Pérez", "Reyes", "Cruz", "Torres", "Medina"],
                 {"M": ["José", "Luis", "Juan", "Ramón", "Héctor", "Miguel", "Rafael", "Ángel"],
                  "F": ["María", "Carmen", "Ana", "Luz", "Gladys", "Iris", "Milagros", "Nilda"]}),
    "chinese": (["Chen", "Wang", "Li", "Zhang", "Liu", "Huang", "Zhao", "Wu"],
                {"M": ["Wei", "Jian", "Guo", "Ming", "Zhiqiang", "Hong"],
                 "F": ["Mei", "Lan", "Xiu", "Hui", "Fang", "Ying"]}),
    "asian": (["Nguyen", "Tran", "Le", "Pham", "Hoang", "Vu", "Dang", "Bui"],
              {"M": ["Minh", "Tuan", "Hung", "Quang", "Thanh", "Duc"],
               "F": ["Lan", "Hoa", "Thao", "Mai", "Huong", "Linh"]}),
    "italian": (["Rossi", "Russo", "Esposito", "Romano", "Colombo", "Ricci", "Marino", "Greco"],
                {"M": ["Giuseppe", "Antonio", "Salvatore", "Vincenzo", "Francesco", "Carmine"],
                 "F": ["Rosa", "Giovanna", "Concetta", "Anna", "Teresa", "Carmela"]}),
    "greek": (["Papadopoulos", "Georgiou", "Nikolaidis", "Pappas", "Dimitriou", "Karras"],
              {"M": ["Georgios", "Dimitrios", "Konstantinos", "Nikolaos", "Ioannis", "Christos"],
               "F": ["Eleni", "Maria", "Georgia", "Athina", "Sofia", "Despina"]}),
    "polish": (["Kowalski", "Nowak", "Wisniewski", "Wojcik", "Kaminski", "Lewandowski"],
               {"M": ["Stanislaw", "Tadeusz", "Jerzy", "Kazimierz", "Zbigniew", "Andrzej"],
                "F": ["Agnieszka", "Halina", "Krystyna", "Danuta", "Barbara", "Elzbieta"]}),
}

# Race (MIMIC label) -> (name pool, ethnicity, {language: probability of a non-English preference})
RACE_PROFILE = {
    "WHITE": ("default", "Not Hispanic or Latino", {"Russian": 0.01, "Italian": 0.01}),
    "BLACK/AFRICAN AMERICAN": ("black", "Not Hispanic or Latino", {}),
    "OTHER": ("default", "Unknown", {"Spanish": 0.15, "Arabic": 0.1}),
    "WHITE - RUSSIAN": ("russian", "Not Hispanic or Latino", {"Russian": 0.8}),
    "WHITE - OTHER EUROPEAN": ("european", "Not Hispanic or Latino", {"Italian": 0.2, "Modern Greek (1453-)": 0.15}),  # pool picked below
    "UNKNOWN": ("default", "Unknown", {}),
    "HISPANIC/LATINO - PUERTO RICAN": ("hispanic", "Hispanic or Latino", {"Spanish": 0.45}),
    "ASIAN - CHINESE": ("chinese", "Not Hispanic or Latino", {"Chinese": 0.65}),
    "HISPANIC OR LATINO": ("hispanic", "Hispanic or Latino", {"Spanish": 0.55}),
    "ASIAN": ("asian", "Not Hispanic or Latino", {"Other": 0.3}),
    "BLACK/CARIBBEAN ISLAND": ("haitian", "Not Hispanic or Latino", {"Haitian": 0.45}),
    "BLACK/CAPE VERDEAN": ("capeverdean", "Not Hispanic or Latino", {"Kabuverdianu": 0.6, "Portuguese": 0.1}),
    "HISPANIC/LATINO - DOMINICAN": ("hispanic", "Hispanic or Latino", {"Spanish": 0.6}),
    "BLACK/AFRICAN": ("black", "Not Hispanic or Latino", {}),
    "WHITE - EASTERN EUROPEAN": ("russian", "Not Hispanic or Latino", {"Russian": 0.3}),
    "PORTUGUESE": ("capeverdean", "Not Hispanic or Latino", {"Portuguese": 0.5}),
}
RACE_GROUP = [("HISPANIC", "Hispanic/Latino"), ("BLACK", "Black"), ("ASIAN", "Asian"), ("WHITE", "White"),
              ("PORTUGUESE", "White"), ("UNKNOWN", "Unknown"), ("OTHER", "Other")]
LANGUAGE_NAME = {"Modern Greek (1453-)": "Greek", "Kabuverdianu": "Cape Verdean Creole",
                 "Haitian": "Haitian Creole", "Chinese": "Cantonese", "Other": "Vietnamese"}

# Disposition the note engine can describe consistently; other MIMIC destinations are pooled into these.
DISPOSITIONS = ["HOME HEALTH CARE", "HOME", "SKILLED NURSING FACILITY", "REHAB"]
# Admission sources that fit an ED-based admission story.
ADMIT_SOURCES = ["EMERGENCY ROOM", "PHYSICIAN REFERRAL", "TRANSFER FROM HOSPITAL", "WALK-IN/SELF REFERRAL",
                 "CLINIC REFERRAL"]


# ---------------------------------------------------------------------------
# Sampling helpers
# ---------------------------------------------------------------------------
def pick(rng: random.Random, dist: dict, allowed=None) -> str:
    items = [(k, v) for k, v in dist.items() if v > 0 and (allowed is None or k in allowed)]
    return rng.choices([k for k, _ in items], [v for _, v in items])[0]


def from_quantiles(rng: random.Random, q: dict, lo: float, hi: float) -> float:
    """Inverse-CDF draw through the MIMIC quantiles (piecewise linear)."""
    pts = [(0.0, lo), (0.10, q["p10"]), (0.25, q["p25"]), (0.50, q["median"]), (0.75, q["p75"]),
           (0.90, q["p90"]), (1.0, hi)]
    u = rng.random()
    for (u0, x0), (u1, x1) in zip(pts, pts[1:]):
        if u <= u1:
            return x0 + (x1 - x0) * (u - u0) / (u1 - u0)
    return hi


def race_group(race: str) -> str:
    return next((grp for key, grp in RACE_GROUP if key in race), "Other")


class CohortRNG(random.Random):
    """Random generator that lets the engine's family-member pick follow the patient's SDOH."""
    family: str | None = None

    def choice(self, seq):
        if self.family and isinstance(seq, list) and "Daughter" in seq and "Son" in seq:
            return self.family
        return super().choice(seq)


def quota(rng: random.Random, n: int, dist: dict, allowed=None) -> list:
    """n category labels whose counts follow dist as closely as possible (largest remainder), shuffled."""
    items = {k: v for k, v in dist.items() if v > 0 and (allowed is None or k in allowed)}
    total = sum(items.values())
    exact = {k: n * v / total for k, v in items.items()}
    counts = {k: int(x) for k, x in exact.items()}
    order = sorted(exact, key=lambda k: (exact[k] - counts[k], rng.random()), reverse=True)
    for k in order[: n - sum(counts.values())]:
        counts[k] += 1
    out = [k for k, c in counts.items() for _ in range(c)]
    rng.shuffle(out)
    return out


def flags(rng: random.Random, n: int, pct: float, among: list[int] | None = None) -> set[int]:
    """Indices of patients who get a yes, so the yes-count is round(n * pct)."""
    pool = list(range(n)) if among is None else list(among)
    k = min(len(pool), int(n * pct / 100 + rng.random()))  # stochastic rounding keeps the expected share exact
    return set(rng.sample(pool, k))


def stratified(rng: random.Random, n: int, q: dict, lo: float, hi: float) -> list[float]:
    """One draw per 1/n slice of the distribution (Latin hypercube), shuffled."""
    class Fixed:
        def __init__(self, u): self.u = u
        def random(self): return self.u
    vals = [from_quantiles(Fixed((i + rng.random()) / n), q, lo, hi) for i in range(n)]
    rng.shuffle(vals)
    return vals


def latent_scores(rng: random.Random, n: int, t: dict) -> dict[str, list[float]]:
    """Correlated normal scores (Gaussian copula) using the MIMIC correlation matrix of age, sex and comorbidities."""
    import numpy as np
    from statistics import NormalDist
    nd = NormalDist()
    cols, m = t["correlation"]["columns"], np.array(t["correlation"]["matrix"], dtype=float)
    # Observed correlations between yes/no flags (phi) understate the latent correlation; convert with the
    # standard tetrachoric / biserial approximation: r_latent = r_obs * sqrt(pq) / pdf(threshold) per binary side.
    prev = {c: (t["sex"]["F"] if c == "female" else t["comorbidity_pct"].get(c)) for c in cols}
    def factor(c):
        if c == "age" or prev[c] is None:
            return 1.0
        q = min(max(prev[c] / 100, 0.01), 0.99)
        return (q * (1 - q)) ** 0.5 / nd.pdf(nd.inv_cdf(q))
    f = np.array([factor(c) for c in cols])
    m = np.clip(m * np.outer(f, f), -0.95, 0.95)
    np.fill_diagonal(m, 1.0)
    vals, vecs = np.linalg.eigh(m)
    m = vecs @ np.diag(np.clip(vals, 1e-3, None)) @ vecs.T  # nearest positive-definite version
    d = np.sqrt(np.diag(m))
    m = m / np.outer(d, d)
    gen = np.random.default_rng(rng.randrange(2**32))
    z = gen.multivariate_normal(np.zeros(len(cols)), m, size=n)
    return {c: z[:, j].tolist() for j, c in enumerate(cols)}


def top_k(scores: list[float], k: int, pool) -> set[int]:
    return set(sorted(pool, key=lambda i: scores[i], reverse=True)[:k])


def plan_cohort(rng: random.Random, n: int, t: dict) -> list[dict]:
    """Per-patient attributes so the cohort follows the MIMIC shares and the main MIMIC correlations
    (age, sex and comorbidities are assigned by rank on correlated latent scores)."""
    cm = t["comorbidity_pct"]
    z = latent_scores(rng, n, t)
    count = lambda pct, size=n: min(size, int(size * pct / 100 + 0.5))  # noqa: E731
    n_f = int(round(n * t["sex"]["F"] / 100))
    female = top_k(z["female"], n_f, range(n))
    sexes = ["F" if i in female else "M" for i in range(n)]
    ages_sorted = sorted(stratified(rng, n, t["age"], 40, 95))
    by_age = sorted(range(n), key=lambda i: z["age"][i])
    ages = [0.0] * n
    for rank, i in enumerate(by_age):
        ages[i] = ages_sorted[rank]
    races = quota(rng, n, t["race"], RACE_PROFILE)
    hfs = quota(rng, n, {"HFpEF": 51.8, "HFrEF": 40.4, "HFmrEF": 7.8})  # MIMIC share of coded subtypes
    marital, insurance = quota(rng, n, t["marital_status"]), quota(rng, n, t["insurance"], {"Medicare", "Private", "Medicaid", "Other"})
    dispo, src = quota(rng, n, t["discharge_location"], DISPOSITIONS), quota(rng, n, t["admission_location"], ADMIT_SOURCES)
    adm_type = quota(rng, n, t["admission_type"])
    los = stratified(rng, n, t["los_days"], 2, 14)
    readmits = [5 if r == "5+" else int(r) for r in quota(rng, n, t["readmissions_within_1y"])]
    readmitted = [i for i in range(n) if readmits[i] > 0]
    gaps = stratified(rng, len(readmitted), t["days_to_first_readmission"], 2, 365) if readmitted else []
    first_gap = {i: gaps[j] for j, i in enumerate(readmitted)}
    f = {k: top_k(z[k], count(cm[k]), range(n)) for k in
         ["cad", "atrial_fibrillation", "obesity", "ckd_any", "copd", "osa", "gout", "anemia", "dyslipidemia", "pad",
          "prior_stroke", "hypertension"]}
    f["prior_mi"] = top_k(z["prior_mi"], count(cm["prior_mi"]), f["cad"])
    f["ckd_stage4_5"] = top_k(z["ckd_stage4_5"], count(cm["ckd_stage4_5"]), f["ckd_any"])
    rest = [i for i in range(n) if i not in f["copd"]]
    f["ever_smoker"] = f["copd"] | top_k(z["ever_smoker"], count(max(0.0, cm["ever_smoker"] - cm["copd"])), rest)
    return [{"sex": sexes[i], "race": races[i], "hf": hfs[i], "marital": marital[i], "insurance": insurance[i],
             "dispo": dispo[i], "source": src[i], "adm_type": adm_type[i], "age": ages[i], "los": los[i],
             "readmits": readmits[i], "first_gap": first_gap.get(i), **{k: i in v for k, v in f.items()}} for i in range(n)]


# ---------------------------------------------------------------------------
# Patient
# ---------------------------------------------------------------------------
def sdoh_for(rng: random.Random, plan: dict, age: int, sex: str) -> dict:
    race = plan["race"]
    pool, ethnicity, langs = RACE_PROFILE[race]
    language = "English"
    for lang, prob in langs.items():
        if rng.random() < prob:
            language = lang
            break
    marital = plan["marital"]
    if marital == "WIDOWED" and age < 55:
        marital = rng.choice(["MARRIED", "SINGLE", "DIVORCED"])
    w = "his" if sex == "M" else "her"
    if marital == "MARRIED":
        living, family = "lives with " + ("his wife" if sex == "M" else "her husband"), "Wife" if sex == "M" else "Husband"
    else:
        rel = rng.choice(["daughter", "son"]) if marital in ("WIDOWED", "DIVORCED") else rng.choice(["sister", "brother", "niece"])
        living, family = rng.choice([("lives alone", rel.title()), (f"lives with {w} {rel}", rel.title())])
    insurance = plan["insurance"]
    dispo = plan["dispo"]
    if dispo in ("SKILLED NURSING FACILITY", "REHAB") and age < 60:
        dispo = "HOME HEALTH CARE"
    return {
        "Race": race, "Race_Group": race_group(race), "Ethnicity": ethnicity, "Language": language,
        "Interpreter_Needed": "Yes" if language != "English" else "No", "Marital_Status": marital,
        "Living_Situation": living, "Insurance": insurance, "Admission_Type": plan["adm_type"],
        "Admission_Location": plan["source"], "Discharge_Location": dispo, "_name_pool": pool, "_family": family,
    }


# Combinations that would point to a well-known real person are never used.
FAMOUS = {"Washington, George", "Jefferson, Thomas", "Adams, John", "Jackson, Michael", "Jackson, Andrew",
          "Brown, James", "Jordan, Michael", "Lincoln, Abraham", "King, Martin", "Green, Al", "Jackson, Janet",
          "Jackson, Jesse", "Turner, Tina", "Robinson, Jackie", "Johnson, Lyndon", "Carter, Jimmy", "Smith, Will",
          "Washington, Denzel", "Williams, Serena", "Williams, Venus", "Taylor, Elizabeth", "Simmons, Richard",
          "Brooks, Garth", "Harris, Kamala", "Clark, Kenneth", "Murphy, Eddie", "Jones, James", "Moore, Demi",
          "Wilson, Woodrow", "Walker, Alice", "Morgan, Tracy", "Evans, Chris", "Wright, Orville", "Parker, Charlie"}


def unique_name(rng: random.Random, used: set, lasts: list[str], firsts: list[str]) -> str:
    for _ in range(500):
        name = f"{rng.choice(lasts)}, {rng.choice(firsts)}"
        if name not in used and name not in FAMOUS:
            break
    used.add(name)
    return name


def mimic_patient(i: int, rng: random.Random, used: set, plan: dict) -> dict:
    """Same fields and clinical logic as g.new_patient, with attributes from the cohort plan."""
    pr = plan.get  # noqa: E731  (planned yes/no flags)
    sex = plan["sex"]
    age_target = int(round(plan["age"]))
    sd = sdoh_for(rng, plan, age_target, sex)
    pool = sd.pop("_name_pool")
    if pool == "european":  # one coherent background per patient
        pool = {"Italian": "italian", "Modern Greek (1453-)": "greek"}.get(sd["Language"], rng.choice(["italian", "greek", "polish"]))
    lasts, firsts = NAMES[pool]
    if pool == "polish" and sex == "F":
        lasts = [n[:-1] + "a" if n.endswith("ski") else n for n in lasts]  # Kowalska, Wisniewska
    if pool == "russian" and sex == "F":
        lasts = [n + "a" for n in lasts]  # Russian surnames take the feminine form
    family = sd.pop("_family")

    mrn = rng.randint(1_000_000, 9_999_999)
    while mrn in used:
        mrn = rng.randint(1_000_000, 9_999_999)
    used.add(mrn)
    admit = date(2015, 3, 1) + timedelta(days=rng.randint(0, (date(2022, 11, 30) - date(2015, 3, 1)).days))
    dob = admit - timedelta(days=age_target * 365 + rng.randint(10, 355) + age_target // 4)
    age = g.age_at(dob, admit)

    # Comorbidities first (MIMIC prevalence), then HF subtype that fits them.
    cad, af = pr("cad"), pr("atrial_fibrillation")
    sub = plan["hf"]
    hf = sub if sub != "HFrEF" else ("HFrEF (ischemic)" if cad else "HFrEF (non-ischemic)")
    ef = {"HFrEF (ischemic)": (20, 38), "HFrEF (non-ischemic)": (18, 38), "HFmrEF": (41, 49), "HFpEF": (50, 65)}[hf]

    height = rng.uniform(1.64, 1.86) if sex == "M" else rng.uniform(1.52, 1.72)
    bmi = rng.uniform(30.2, 41) if pr("obesity") else rng.uniform(20.5, 29.6)
    weight = round(bmi * height**2)
    want_ckd = pr("ckd_any")
    want_45 = want_ckd and pr("ckd_stage4_5")
    for _ in range(2000):  # creatinine consistent with planned CKD band (no ESRD: eGFR >= 15)
        cr = round(rng.uniform(0.6, 3.6), 1)
        gfr = g.egfr(cr, age, sex)
        band = "45" if 15 <= gfr < 30 else "3" if 30 <= gfr < 60 else "none" if gfr >= 60 else "esrd"
        if band == ("45" if want_45 else "3" if want_ckd else "none"):
            break
    sbp = int(min(190, max(98, round(rng.gauss(138, 20)))))
    dbp = int(min(105, max(55, round(sbp * 0.56 + rng.uniform(-8, 8)))))
    los = int(round(plan["los"]))
    p = {
        "Patient_ID": f"MS-{i:04d}", "MRN": mrn,
        "Name": unique_name(rng, used, lasts, firsts[sex]),
        "DOB": dob.isoformat(), "Age": age, "Sex": sex, **sd, "HF_Type": hf, "EF_pct": rng.randint(*ef),
        "BP_mmHg": f"{sbp}/{dbp}", "HR_bpm": rng.randint(72, 100) if af else rng.randint(66, 108),
        "RR_bpm": rng.randint(18, 28),
        "SpO2": rng.choice(["91% on 2 L NC", "92% on 2 L NC", "94% on 2 L NC", "95% RA", "96% RA"]),
        "Temp_F": round(rng.uniform(97.8, 99.3), 1), "Weight_kg": weight, "BMI": round(weight / height**2, 1),
        "Creatinine_baseline": cr, "Creatinine_peak": round(cr + rng.uniform(0.1, 0.6), 1),
        "BNP_pg_mL": rng.randint(500, 2000) if hf != "HFpEF" else rng.randint(300, 1100),
        "Glucose_mg_dL": rng.randint(130, 320), "HbA1c_pct": round(rng.uniform(6.5, 10.4), 1),
        "Potassium_mEq_L": round(rng.uniform(3.6, 5.6), 1), "LOS_days": los, "Admit_Date": admit.isoformat(),
        "IV_Loop_Diuretic": None, "Outpatient_within_12mo": "Yes", "ESRD_Dialysis": "No", "LVAD_OHT": "No",
        "IV_loop_doses_geq2": "Yes", "LOS_geq_24h": "Yes", "Baseline_renal_function": "Yes", "Final_Cohort": "Yes",
    }
    p["eGFR_baseline"] = g.egfr(cr, age, sex)
    c = ["T2DM"] + (["HTN"] if pr("hypertension") else [])
    if cad:
        c.append("CAD")
        if pr("prior_mi"):
            c.append("prior MI")
    if p["BMI"] >= 30:
        c.append("obesity")
    if g.ckd_stage(p["eGFR_baseline"]):
        c.append(g.ckd_stage(p["eGFR_baseline"]))
    if af:
        c.append("atrial fibrillation")
    for name, key in [("dyslipidemia", "dyslipidemia"), ("anemia", "anemia"), ("COPD", "copd"), ("OSA", "osa"),
                      ("gout", "gout"), ("PAD", "pad"), ("prior stroke", "prior_stroke")]:
        if pr(key):
            c.append(name)
    p["_comorbid"] = c
    p["Comorbidities"] = ", ".join(c)
    p["_smoker"] = "COPD" in c or pr("ever_smoker")
    meds = g.new_home_meds(p, rng)
    p["_home"] = meds
    p["Home_Meds"] = "; ".join(meds)
    home_daily = g.daily_doses(meds)["furosemide"]
    iv_each = min(120, max(40, int(round(home_daily * rng.uniform(2.0, 2.5) / 2 / 20) * 20)))
    p["IV_Loop_Diuretic"] = f"furosemide {iv_each} mg IV q12h"
    p["_complaint"] = rng.choice(g.COMPLAINTS)
    p["_precip"] = rng.randrange(len(g.PRECIPITANTS))
    p["_dm_year"] = admit.year - rng.randint(2, 22)
    p["_family"] = family
    p["_readmits"] = plan["readmits"]
    p["_first_gap"] = plan["first_gap"]
    p["Allergies"] = rng.choices([a for a, _ in g.ALLERGIES], [w for _, w in g.ALLERGIES])[0]
    p["Source"] = "New (MIMIC-shaped)"
    return p


# ---------------------------------------------------------------------------
# Note text that follows the SDOH (wraps the engine's note writers)
# ---------------------------------------------------------------------------
def social(p, rng, w):
    smoke = ("former smoker, 30 pack-years, quit 8 years ago" if "COPD" in p["_comorbid"]
             else "former smoker, quit over 20 years ago" if p["_smoker"] else "never smoker")
    smoke_prose = {"never smoker": "has never smoked",
                   "former smoker, quit over 20 years ago": "quit smoking more than 20 years ago",
                   "former smoker, 30 pack-years, quit 8 years ago":
                       "is a former smoker with 30 pack-years who quit 8 years ago"}[smoke]
    alcohol = rng.choice(["drinks rarely", "does not drink", "has one or two drinks a week"])
    living = p["Living_Situation"]
    marital = {"MARRIED": "is married", "WIDOWED": "is widowed", "DIVORCED": "is divorced",
               "SINGLE": "has never married"}.get(p["Marital_Status"], "")
    if p["Age"] >= 65:
        work = rng.choice([f"{w['He']} is retired.", f"{w['He']} is a retired machinist.",
                           f"{w['He']} retired from work as a home health aide.", f"{w['He']} is retired from the post office."])
    elif p["Insurance"] in ("Medicare", "Medicaid"):
        work = f"{w['He']} stopped working because of {w['his']} heart failure and receives disability benefits."
    else:
        work = rng.choice([f"{w['He']} works part-time as a cashier.", f"{w['He']} works as a delivery driver.",
                           f"{w['He']} works in building maintenance."])
    lang = (f" {w['His']} preferred language is {LANGUAGE_NAME.get(p['Language'], p['Language'])}."
            if p["Interpreter_Needed"] == "Yes" else "")
    cover = {"Medicare": "Medicare", "Medicaid": "Medicaid", "Private": "a commercial plan",
             "Other": "other coverage"}[p["Insurance"]]
    return smoke, (f"{w['He']} {smoke_prose}, {alcohol}, and does not use drugs. {w['He']} {marital} and {living}. "
                   f"{work} Insurance is {cover}.{lang}")


def interpreter_line(p, w):
    if p["Interpreter_Needed"] != "Yes":
        return ""
    lang = LANGUAGE_NAME.get(p["Language"], p["Language"])
    return f"History was obtained with a {lang} medical interpreter. "


_plan = g.discharge_plan
GDMT_DEFER_P = 0.6  # share of would-be quadruple-therapy discharges where one newly started class waits for clinic


def discharge_plan(p, course, rng):
    """Engine plan, but sequential GDMT start for some HFrEF patients (registry quad-therapy rates are < 30%)."""
    plan = _plan(p, course, rng)
    meds = plan["meds"]
    quad = (g.is_reduced(p["HF_Type"]) and g.has(meds, "carvedilol", "metoprolol")
            and g.has(meds, "losartan", "lisinopril", "sacubitril-valsartan") and g.has(meds, "spironolactone")
            and g.has(meds, "empagliflozin"))
    new_sglt2 = any(ch.startswith("NEW: empagliflozin") for ch in plan["changes"])
    new_mra = any(ch.startswith("NEW: spironolactone") for ch in plan["changes"])
    if quad and (new_sglt2 or new_mra) and rng.random() < GDMT_DEFER_P:
        if new_sglt2:
            plan["meds"] = [m for m in meds if g.drug(m) != "empagliflozin"]
            plan["changes"] = [c for c in plan["changes"] if not c.startswith("NEW: empagliflozin")]
            plan["deferred"].append("SGLT2 inhibitor deferred to the first heart failure clinic visit: one new drug "
                                    "class at a time after diuresis, with a BMP in 1 week")
        else:
            plan["meds"] = [m for m in meds if g.drug(m) != "spironolactone"]
            plan["changes"] = [c for c in plan["changes"] if not c.startswith("NEW: spironolactone")]
            plan["deferred"].append(f"MRA deferred to the first heart failure clinic visit to recheck potassium and "
                                    f"creatinine after diuresis (one new drug class at a time; discharge K {plan['k']}, "
                                    f"eGFR {plan['egfr']})")
    return plan


g.discharge_plan = discharge_plan

_ed, _hp, _dc, _nursing, _instr = g.ed_note, g.hp_note, g.discharge_note, g.nursing_notes, g.patient_instructions
ARRIVALS = ["presents via EMS with", "was brought in by EMS for", "came to the ED with about a week of"]


def ed_note(p, d1, bits, rng):
    text = _ed(p, d1, bits, rng)
    w = bits["w"]
    new = {"TRANSFER FROM HOSPITAL": "was transferred from an outside hospital ED with",
           "PHYSICIAN REFERRAL": f"was sent in by {w['his']} cardiologist with",
           "CLINIC REFERRAL": "was sent from clinic with",
           "WALK-IN/SELF REFERRAL": "came to the ED with about a week of"}.get(p["Admission_Location"])
    if new:
        for a in ARRIVALS:
            text = text.replace(a, new, 1)
    if p["Admission_Location"] != "EMERGENCY ROOM":
        text = text.replace("EMS gave sublingual nitroglycerin 0.4 mg once en route for the high blood pressure. ", "")
    return interpreter_line(p, w) + text


def hp_note(p, d1, bits, rng):
    return interpreter_line(p, bits["w"]) + _hp(p, d1, bits, rng)


def discharge_note(p, course, plan, bits, rng):
    text = _dc(p, course, plan, bits, rng)
    w, dispo = bits["w"], p["Discharge_Location"]
    hh = "Home health nursing was arranged for weight, blood pressure and medication checks."
    if dispo in ("SKILLED NURSING FACILITY", "REHAB"):
        place = "a skilled nursing facility" if dispo == "SKILLED NURSING FACILITY" else "an acute rehabilitation unit"
        text = text.replace(f"PT cleared {w['him']} for discharge home.",
                            f"PT recommended short-term rehabilitation before going home.")
        text = text.replace("walking independently", "walking with a rolling walker and standby assist")
        text = text.replace(hh, "")
        text = text.replace(f"{w['He']} was given a home scale.", "")
        text += (f" {w['He']} is discharged to {place} for strengthening and medication management; the facility "
                 f"should weigh {w['him']} daily and call the heart failure clinic for the same weight triggers.")
    elif dispo == "HOME HEALTH CARE":
        text = text.replace(hh, "")
        text += f" {w['He']} is discharged home with home health services. {hh}"
    else:
        text = text.replace(hh, "")
        text += (f" {w['He']} is discharged home with {w['his']} {p['Living_Situation'].split()[-1]}; no home services were needed."
                 if p["Living_Situation"] != "lives alone" else f" {w['He']} is discharged home; no home services were needed.")
    return re.sub(r" {2,}", " ", text)


def nursing_notes(p, course, plan, bits, rng):
    out = _nursing(p, course, plan, bits, rng)
    if p["Interpreter_Needed"] == "Yes":
        lang = LANGUAGE_NAME.get(p["Language"], p["Language"])
        out = [(t, a, d, x.replace("using teach-back", f"with a {lang} interpreter using teach-back")) for t, a, d, x in out]
    if p["Discharge_Location"] in ("SKILLED NURSING FACILITY", "REHAB"):
        last = out[-1]
        txt = re.sub(r"Left the unit .*$", "Report called to the receiving facility; left the unit by stretcher with "
                     "transport, with belongings and the medication list.", last[3])
        out[-1] = (last[0], last[1], last[2], txt)
    return out


def patient_instructions(p, plan, bits):
    text = _instr(p, plan, bits)
    if p["Interpreter_Needed"] == "Yes":
        lang = LANGUAGE_NAME.get(p["Language"], p["Language"])
        text += f"\n\nThese instructions were reviewed with a {lang} interpreter and a translated copy was provided."
    return text


g.social, g.ed_note, g.hp_note = social, ed_note, hp_note
g.discharge_note, g.nursing_notes, g.patient_instructions = discharge_note, nursing_notes, patient_instructions


def fit_encounters_to_dispo(p, encounters, plan):
    """A patient discharged to a facility does not get home phone calls in the first two weeks."""
    if p["Discharge_Location"] not in ("SKILLED NURSING FACILITY", "REHAB"):
        if p["Discharge_Location"] == "HOME":
            for e in encounters:
                e["notes"] = [(t, a, d, x.replace("A home health nurse visit is set for tomorrow.", ""))
                              for t, a, d, x in e["notes"]]
        return encounters
    cutoff = plan["date"] + timedelta(days=14)
    return [e for e in encounters if not (e["type"] == "Telephone" and plan["date"] < e["date"] <= cutoff)]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
SDOH_COLS = ["Race", "Race_Group", "Ethnicity", "Language", "Interpreter_Needed", "Marital_Status",
             "Living_Situation", "Insurance", "Admission_Type", "Admission_Location", "Discharge_Location"]


def comparison(df: pd.DataFrame, t: dict, adm: pd.DataFrame) -> pd.DataFrame:
    rows = [("Age", "median", df.Age.median(), t["age"]["median"]),
            ("LOS_days", "median", df.LOS_days.median(), t["los_days"]["median"])]
    for col, key in [("Sex", "sex"), ("Race", "race"), ("Insurance", "insurance"), ("Language", "language"),
                     ("Marital_Status", "marital_status"), ("Discharge_Location", "discharge_location")]:
        share = df[col].value_counts(normalize=True) * 100
        for k, v in t[key].items():
            rows.append((col, k, round(share.get(k, 0.0), 1), v))
    cm = df.Comorbidities.str.lower()
    for name, key in [("atrial fibrillation", "atrial_fibrillation"), ("cad", "cad"), ("ckd", "ckd_any"),
                      ("copd", "copd"), ("obesity", "obesity"), ("dyslipidemia", "dyslipidemia"),
                      ("anemia", "anemia"), ("htn", "hypertension")]:
        rows.append(("Comorbidity %", name, round(100 * cm.str.contains(name).mean(), 1), t["comorbidity_pct"][key]))
    nre = df.Num_Readmissions_1y.clip(upper=5).map(lambda v: "5+" if v >= 5 else str(v)).value_counts(normalize=True) * 100
    for k, v in t["readmissions_within_1y"].items():
        rows.append(("Readmissions within 1 year", k, round(nre.get(k, 0.0), 1), v))
    rows.append(("Readmitted within 30 days", "%", round(100 * (df.Readmitted_30d == "Yes").mean(), 1), t["readmit_within_30d_pct"]))
    re_ = adm[adm.Admission_Kind == "Readmission"]
    first = re_.sort_values("Admission_Number").drop_duplicates("Patient_ID")
    if len(first):
        rows.append(("Days to first readmission", "median", float(first.Days_Since_Prior_Discharge.median()),
                     t["days_to_first_readmission"]["median"]))
        hf_share = 100 * (re_.Reason_Group == "Heart failure").mean()
        rows.append(("Readmission reason", "Heart failure %", round(hf_share, 1), t["readmission_reason"]["Heart failure"]))
    # Key correlations (phi) vs MIMIC
    import numpy as np
    cols, m = t["correlation"]["columns"], np.array(t["correlation"]["matrix"])
    cmx = df.Comorbidities.str.lower()
    feat = {"age": df.Age.astype(float), "female": (df.Sex == "F").astype(int),
            "cad": cmx.str.contains(r"\bcad\b").astype(int), "prior_mi": cmx.str.contains("prior mi").astype(int),
            "obesity": cmx.str.contains("obesity").astype(int), "osa": cmx.str.contains("osa").astype(int),
            "atrial_fibrillation": cmx.str.contains("atrial fibrillation").astype(int)}
    for a_, b_ in [("cad", "prior_mi"), ("obesity", "osa"), ("age", "obesity"), ("age", "atrial_fibrillation")]:
        r = float(np.corrcoef(feat[a_], feat[b_])[0, 1]) if feat[a_].std() and feat[b_].std() else float("nan")
        rows.append(("Correlation", f"{a_} x {b_}", round(r, 2), round(m[cols.index(a_), cols.index(b_)], 2)))
    return pd.DataFrame(rows, columns=["Field", "Value", "Synthetic", "MIMIC-IV target"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    t = json.loads(TARGETS_FILE.read_text())
    rng = CohortRNG(args.seed)
    used: set = set()  # MRNs and names already given
    plans = plan_cohort(rng, args.n, t)
    patients = [mimic_patient(i, rng, used, plan) for i, plan in enumerate(plans, start=1)]

    # Realistic note text: own random stream, so the clinical cohort is unchanged.
    styler = ns.Styler(args.seed, len(patients), [p["Name"] for p in patients], FAMOUS,
                       [(lasts, firsts["M"] + firsts["F"]) for k, (lasts, firsts) in NAMES.items()
                        if k not in ("russian", "polish")])  # these need gendered surnames
    for p in patients:
        styler.setup_patient(p)
    phi_rows = []

    rows, notes_rows, validation, admissions = [], [], [], []
    enc_id, note_id = 7001, 1
    for p in patients:
        rng.family = p["_family"]
        encounters, plan, course = g.build_encounters(p, rng)
        rng.family = None
        encounters = fit_encounters_to_dispo(p, encounters, plan)
        issues = g.rule_check(p, plan, course, encounters)
        # Readmissions within 1 year; index follow-ups after the first readmission are dropped so no later
        # clinic note ignores the hospital stay.
        slots = ra.schedule(rng, t, plan["date"], p["_readmits"], t["los_days"], from_quantiles, p["_first_gap"])
        admissions.append({"Patient_ID": p["Patient_ID"], "Admission_Number": 1, "Admission_Kind": "Index",
                           "Admit_Date": p["Admit_Date"], "Discharge_Date": plan["date"].isoformat(),
                           "LOS_days": p["LOS_days"], "Days_Since_Prior_Discharge": "", "Within_30d_of_Prior": "",
                           "Reason": f"Acute decompensated {p['HF_Type']}", "Reason_Group": "Heart failure",
                           "Admit_Weight_kg": p["Weight_kg"], "Discharge_Weight_kg": plan["weight"],
                           "Admit_Creatinine": p["Creatinine_baseline"], "Discharge_Creatinine": plan["cr"],
                           "Discharge_eGFR": plan["egfr"], "Discharge_Location": p["Discharge_Location"],
                           "Medication_Changes": "; ".join(plan["changes"]), "Discharge_Meds": "; ".join(plan["meds"])})
        if slots:
            first = slots[0][0]
            encounters = [e for e in encounters if e["type"] == "Inpatient" or e["date"] < first]
            followup_notes = [n for e in encounters if e["type"] != "Inpatient" for n in e["notes"]]
            start_meds, fu_log = ra.replay_followups(plan["meds"], followup_notes, first)
            state = {"meds": start_meds, "cr": plan["cr"], "weight": plan["weight"], "dc_date": plan["date"],
                     "dispo": p["Discharge_Location"], "hgb": p["Hemoglobin_g_dL"],
                     "language_name": LANGUAGE_NAME.get(p["Language"], p["Language"])}
            p["_fu_log"] = fu_log
            w = g.who(p)
            for k, (admit, los) in enumerate(slots, start=1):
                reason = ra.pick_reason(rng, t, state["meds"], p["_comorbid"])
                dispo = pick(rng, t["discharge_location"], DISPOSITIONS)
                if dispo in ("SKILLED NURSING FACILITY", "REHAB") and g.age_at(date.fromisoformat(p["DOB"]), admit) < 60:
                    dispo = "HOME HEALTH CARE"
                enc, arow = ra.readmission(p, state, k, admit, los, reason, dispo, rng, w)
                encounters.append(enc)
                admissions.append(arow)
        n_re = len(slots)
        n_notes = sum(len(e["notes"]) for e in encounters)
        dob = date.fromisoformat(p["DOB"])
        for e in sorted(encounters, key=lambda e: e["date"]):
            inpatient = e["type"] == "Inpatient"
            last_day = max(when for _, _, when, _ in e["notes"])
            stay = styler.start_stay(p, e["date"], e["notes"]) if inpatient else None
            for note_type, author, when, text in e["notes"]:
                clean = g.id_line(p, f"ENC-{enc_id}", rng) + re.sub(
                    r"\b([Aa]) (8\d|11|18)-year-old", r"\1n \2-year-old", re.sub(r"[ ]{2,}", " ", text)).replace(" \n", "\n")
                styled, meta, spans = styler.style(p, note_type, author, when, clean, enc_id, stay,
                                                   last_day if inpatient else None, dob)
                for typ, a, b, txt in spans:
                    phi_rows.append({"Note_ID": f"NOTE-{note_id:06d}", "Patient_ID": p["Patient_ID"], "PHI_Type": typ,
                                     "Start": a, "End": b, "Text": txt})
                notes_rows.append({
                    "Patient_ID": p["Patient_ID"], "MRN": p["MRN"], "Encounter_ID": f"ENC-{enc_id}",
                    "Encounter_Date": when.isoformat(),
                    "Admission_Date": e["date"].isoformat() if inpatient else "",
                    "Discharge_Date": last_day.isoformat() if inpatient else "",
                    "Note_Type": note_type,
                    "Note_Text": styled, "Note_Text_Clean": clean,
                    "Encounter_Type": e["type"], "Note_ID": f"NOTE-{note_id:06d}", "Note_Date": when.isoformat(),
                    "Note_Time": meta["Note_Time"], "Author_Service": author, "Author": meta["Author"],
                    "Author_ID": meta["Author_ID"], "Author_Role": meta["Author_Role"],
                })
                note_id += 1
            enc_id += 1
        row = {"Synthetic_Record": "Yes - fictional patient, not derived from any real person"}
        row.update({k: v for k, v in p.items() if not k.startswith("_")})
        row["Followup_Med_Changes_Before_Readmission"] = "; ".join(p.get("_fu_log", []))
        row.update({
            "Height_cm": round((p["Weight_kg"] / p["BMI"]) ** 0.5 * 100),
            "Discharge_Date": plan["date"].isoformat(), "Discharge_Weight_kg": plan["weight"],
            "Discharge_Creatinine": plan["cr"], "Discharge_eGFR": plan["egfr"], "Discharge_Potassium": plan["k"],
            "Discharge_Meds": "; ".join(plan["meds"]), "Num_Encounters": len(encounters), "Num_Notes": n_notes,
            "Num_Readmissions_1y": n_re,
            "Readmitted_30d": "Yes" if slots and (slots[0][0] - plan["date"]).days <= 30 else "No",
        })
        rows.append(row)
        validation.append({"Patient_ID": p["Patient_ID"], "Rule_Check": "FAIL" if issues else "PASS",
                           "Issues": "; ".join(issues)})

    first = ["Synthetic_Record", "Patient_ID", "MRN", "Name", "DOB", "Age", "Sex", "Phone"] + SDOH_COLS
    df = pd.DataFrame(rows)
    df = df[first + [c for c in df.columns if c not in first]]
    summary = pd.DataFrame([
        ("Target cohort (aggregate shares only)", t["source"]),
        ("Synthetic patients generated", len(df)),
        ("Seed", args.seed),
        ("Note", "All patients are fictional. Small samples will not match the targets exactly; "
                 "compare at 50+ patients."),
    ], columns=["Item", "Value"])
    dictionary = pd.DataFrame([
        ("Race", "MIMIC-IV race label, sampled at the MIMIC HF + T2DM cohort share."),
        ("Race_Group / Ethnicity", "Race collapsed to White, Black, Hispanic/Latino, Asian, Other, Unknown; "
                                   "Hispanic or Latino ethnicity from the race label."),
        ("Language / Interpreter_Needed", "Preferred language, conditional on race; non-English patients have "
                                          "interpreter use documented in ED, H&P, nursing and instruction notes."),
        ("Marital_Status / Living_Situation", "MIMIC marital status; living situation and the family member named "
                                              "in the notes follow it."),
        ("Insurance", "Medicare, Medicaid, Private or Other at MIMIC shares."),
        ("Admission_Type / Admission_Location", "MIMIC labels; the ED note's arrival story follows the location."),
        ("Discharge_Location", "Home, home health, SNF or rehab (other MIMIC destinations pooled); discharge and "
                               "nursing notes and post-discharge calls follow it."),
        ("Num_Readmissions_1y / Readmitted_30d", "Readmissions within 365 days of the index discharge (MIMIC "
                                                 "distribution) and whether the first came within 30 days."),
        ("Admissions (sheet)", "One row per hospital stay: index plus readmissions, with dates, LOS, reason, "
                               "weights, creatinine, eGFR, discharge location, medication changes and discharge meds."),
        ("Readmission notes", "Each readmission has an ED note, H&P, one progress note per hospital day and a "
                              "discharge summary. Home medications equal the previous discharge list. Index follow-up "
                              "visits dated after the first readmission are removed."),
        ("Note_Text", "Realistic, unstructured note as a clinician would write it: EHR header, the author's own "
                      "style (sections or prose, shorthand, brand names, date format), signature and attestation, "
                      "occasional typos. Same clinical facts as Note_Text_Clean (checked note by note)."),
        ("Note_Text_Clean", "The engine's canonical note. All clinical checks run on this text."),
        ("Author / Author_ID / Author_Role / Note_Time", "Fictional clinician from the Clinicians sheet, and the "
                                                       "time of service."),
        ("PHI_Annotations (sheet)", "Character offsets of every identifier in Note_Text (PATIENT, STAFF, MRN, "
                                    "ACCOUNT, DATE, PHONE, LOCATION, AGE over 89), for de-identification work."),
        ("Phone", "Fictional patient phone number in the 555-0100 to 555-0199 range reserved for fiction."),
        ("Correlations", "Age, sex and comorbidities are assigned by rank on correlated latent scores (Gaussian "
                         "copula on the MIMIC correlation matrix, tetrachoric-adjusted)."),
    ], columns=["Column", "Description"])
    comp = comparison(df, t, pd.DataFrame(admissions))
    sheets = {
        "Patients": df,
        "Encounters_Notes": pd.DataFrame(notes_rows),
        "PHI_Annotations": pd.DataFrame(phi_rows),
        "Clinicians": pd.DataFrame([{
            "Clinician_ID": c.id, "Name": c.full, "Credential": c.cred, "Role": c.role, "Service": c.service,
            "Synthetic": "Yes - fictional clinician", "Terseness": round(c.style["terse"], 2),
            "Writes_In_Sections": c.style["sections"], "Date_Format": c.style["date"],
            "Brand_Name_Share": c.style["brand"], "Typo_Rate": c.style["typo"],
            "Uses_Dictation": c.style["dictated"]} for cs in styler.roster.values() for c in cs]),
        "Admissions": pd.DataFrame(admissions),
        "Validation": pd.DataFrame(validation),
        # Synthetic shares only: MIMIC-derived targets stay in a separate, git-ignored file (written below).
        "Cohort_Distribution": comp.drop(columns=["MIMIC-IV target"]),
        "Cohort_Summary": summary,
        "Data_Dictionary": dictionary,
    }
    out = args.out or HERE / f"mimic_synthetic_{len(df)}patients.xlsx"
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        for name, d in sheets.items():
            d.to_excel(xw, sheet_name=name, index=False)
    private = out.with_name(f"mimic_comparison_{out.stem}.xlsx")  # MIMIC-derived: never commit or share
    comp.to_excel(private, index=False)
    print(f"Wrote {out.name} (and {private.name}, synthetic vs MIMIC targets, git-ignored)")
    for name, d in sheets.items():
        print(f"  {name}: {d.shape[0]} rows")
    v = sheets["Validation"]
    print("Rule check:", v.Rule_Check.value_counts().to_dict())
    for _, r in v[v.Rule_Check == "FAIL"].iterrows():
        print(f"  {r.Patient_ID}: {r.Issues}")


if __name__ == "__main__":
    main()
