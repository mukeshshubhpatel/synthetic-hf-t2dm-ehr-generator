"""
Independent clinical audit of a synthetic HF + T2DM cohort workbook.

Reads only the Excel output (not the generator's code or internal state) and
re-checks every patient row and every note: clinical rules, dosing, and that
values agree across the Patients sheet and all notes.

Run with: python audit_cohort_v2.py [FILE.xlsx]
"""
from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

DEFAULT = Path(__file__).with_name("synthetic_hf_cohort_70patients_v2.xlsx")

MAX_MG_DAY = {"furosemide": 600, "atorvastatin": 80, "aspirin": 325, "metformin": 2550, "losartan": 150,
              "lisinopril": 80, "amlodipine": 10, "carvedilol": 100, "apixaban": 10, "spironolactone": 50,
              "empagliflozin": 25, "linagliptin": 5, "allopurinol": 800, "metoprolol": 200}
PER_DAY = {"daily": 1, "nightly": 1, "bid": 2, "tid": 3}
RAAS = ("losartan", "lisinopril", "sacubitril-valsartan")
# Common first names by typical sex (independent list, used to flag name/sex contradictions).
_M = ("James Robert John Michael David William Richard Joseph Thomas Charles Daniel Matthew Anthony Mark Donald "
      "Steven Paul Andrew Kenneth George Edward Ronald Raymond Carlos Timothy Joshua Brian Kevin Jason Gary Larry")
_F = ("Mary Patricia Jennifer Linda Barbara Elizabeth Susan Jessica Sarah Karen Nancy Lisa Betty Margaret Sandra "
      "Dorothy Maria Carol Ruth Sharon Michelle Laura Donna Gloria Angela Deborah Stephanie Amanda Melissa Rebecca Emily")
NAME_SEX = {**{n: "M" for n in _M.split()}, **{n: "F" for n in _F.split()}}


def egfr(cr, age, sex):
    k, a = (0.7, -0.241) if sex == "F" else (0.9, -0.302)
    v = 142 * min(cr / k, 1) ** a * max(cr / k, 1) ** -1.2 * 0.9938 ** age
    return round(v * (1.012 if sex == "F" else 1))


def ckd(g):
    return None if g >= 60 else "CKD 3a" if g >= 45 else "CKD 3b" if g >= 30 else "CKD 4" if g >= 15 else "CKD 5"


def meds_of(text):
    return [m.strip() for m in re.split(r";|\n- ", text) if m.strip()]


def name(m):
    return m.split()[0].lower()


def mg_day(meds):
    out = {}
    for m in meds:
        r = re.match(r"([a-z]+)(?: [a-z]+)? (\d+(?:\.\d+)?) mg (\w+)", m.lower())
        if r:
            out[r.group(1)] = float(r.group(2)) * PER_DAY.get(r.group(3), 1)
    return out


def apixaban_ok(med, age, wt, cr):
    want = "2.5" if (age >= 80) + (wt <= 60) + (cr >= 1.5) >= 2 else "5"
    return f"apixaban {want} mg BID" in med


def med_checks(where, meds, p, gfr, cr, wt, k=None):
    """Drug-condition and drug-drug checks for one medication list."""
    out = []
    names = [name(m) for m in meds]
    comorb = p["Comorbidities"]
    for drug_, mg in mg_day(meds).items():
        if drug_ in MAX_MG_DAY and mg > MAX_MG_DAY[drug_]:
            out.append(f"{where}: {drug_} {mg:g} mg/day above max")
    met = next((m for m in meds if name(m) == "metformin"), None)
    if met:
        allowed = "1000 mg BID" if gfr >= 45 else "500 mg BID" if gfr >= 30 else None
        if allowed is None or allowed not in met:
            out.append(f"{where}: {met} with eGFR {gfr}")
    if "apixaban" in names:
        apx = next(m for m in meds if name(m) == "apixaban")
        if not apixaban_ok(apx, p["Age"], wt, cr):
            out.append(f"{where}: {apx} wrong for age {p['Age']}, wt {wt}, Cr {cr}")
        if "aspirin" in names:
            out.append(f"{where}: aspirin + apixaban")
    if ("atrial fibrillation" in comorb) != ("apixaban" in names):
        out.append(f"{where}: AF vs anticoagulant mismatch")
    if sum(n in RAAS for n in names) > 1:
        out.append(f"{where}: dual RAAS blockade")
    if "spironolactone" in names and (gfr < 30 or (k is not None and k > 5.0)):
        out.append(f"{where}: spironolactone with eGFR {gfr}, K {k}")
    if "empagliflozin" in names and gfr < 20:
        out.append(f"{where}: empagliflozin with eGFR {gfr}")
    if "amlodipine" in names and p["HF_Type"].startswith("HFrEF") and where.startswith("discharge"):
        out.append(f"{where}: amlodipine continued in HFrEF")
    if "aspirin" in names and not re.search(r"CAD|prior MI|PAD|prior stroke", comorb) and p["Source"] == "New":
        out.append(f"{where}: aspirin without ASCVD")
    return out


def num(pattern, text, cast=float):
    m = re.search(pattern, text)
    return cast(m.group(1)) if m else None


def audit_patient(p, notes):
    issues = []
    add = issues.append
    admit, dob = date.fromisoformat(p["Admit_Date"]), date.fromisoformat(p["DOB"])
    dc_date = date.fromisoformat(p["Discharge_Date"])
    sex = p["Sex"]

    # --- structured data ---
    if admit.year - dob.year - ((admit.month, admit.day) < (dob.month, dob.day)) != p["Age"]:
        add("Age vs DOB at admission")
    if egfr(p["Creatinine_baseline"], p["Age"], sex) != p["eGFR_baseline"]:
        add("eGFR_baseline vs creatinine")
    if egfr(p["Discharge_Creatinine"], p["Age"], sex) != p["Discharge_eGFR"]:
        add("Discharge_eGFR vs discharge creatinine")
    listed = re.search(r"CKD \w+", p["Comorbidities"])
    if (listed.group(0) if listed else None) != ckd(p["eGFR_baseline"]):
        add(f"CKD listing vs eGFR {p['eGFR_baseline']}")
    if ("obesity" in p["Comorbidities"]) != (p["BMI"] >= 30):
        add("obesity vs BMI")
    if abs(p["Weight_kg"] / (p["Height_cm"] / 100) ** 2 - p["BMI"]) > 0.6 or not 145 <= p["Height_cm"] <= 200:
        add("height/weight/BMI inconsistent")
    lo, hi = {"HFrEF": (0, 40), "HFmrEF": (41, 49), "HFpEF": (50, 100)}[p["HF_Type"].split()[0]]
    if not lo <= p["EF_pct"] <= hi:
        add("EF vs HF type")
    if p["HF_Type"] == "HFrEF (ischemic)" and "CAD" not in p["Comorbidities"]:
        add("ischemic without CAD")
    if p["HF_Type"] == "HFrEF (non-ischemic)" and re.search(r"CAD|prior MI", p["Comorbidities"]):
        add("non-ischemic with CAD/MI")
    anemic = p["Hemoglobin_g_dL"] < (13 if sex == "M" else 12)
    if anemic != ("anemia" in p["Comorbidities"]):
        add(f"anemia listing vs Hgb {p['Hemoglobin_g_dL']}")
    if p["Creatinine_peak"] < p["Creatinine_baseline"] or p["Discharge_Creatinine"] > p["Creatinine_peak"]:
        add("creatinine baseline/peak/discharge order")
    if dc_date != admit + timedelta(days=int(p["LOS_days"])):
        add("discharge date != admit + LOS")
    if (dc_date - admit).days < 1:
        add("LOS < 24 h")

    home, dc = meds_of(p["Home_Meds"]), meds_of(p["Discharge_Meds"])
    issues += med_checks("home", home, p, p["eGFR_baseline"], p["Creatinine_baseline"], p["Weight_kg"])
    issues += med_checks("discharge", dc, p, p["Discharge_eGFR"], p["Discharge_Creatinine"],
                         p["Discharge_Weight_kg"], p["Discharge_Potassium"])
    dcn = [name(m) for m in dc]
    if p["HF_Type"].startswith("HFrEF") and not {"carvedilol", "metoprolol"} & set(dcn):
        add("HFrEF discharged without beta-blocker")
    sglt2_missing = p["Discharge_eGFR"] >= 20 and "empagliflozin" not in dcn
    if any("potassium chloride" in m for m in dc) and p["Discharge_Potassium"] >= 4.0:
        add("KCl with discharge K >= 4.0")
    if any("insulin glargine" in m for m in dc) != (p["HbA1c_pct"] >= 9 or (p["HbA1c_pct"] >= 8 and p["Discharge_eGFR"] < 30)):
        add("discharge insulin vs HbA1c")

    # --- notes ---
    if notes.Encounter_ID.nunique() != p["Num_Encounters"] or len(notes) != p["Num_Notes"]:
        add("encounter/note counts")
    if not 2 <= notes.Encounter_ID.nunique() <= 8:
        add("encounters outside 2-8")
    d = notes.assign(nd=pd.to_datetime(notes.Note_Date))
    if list(d.nd) != sorted(d.nd):
        add("notes not in date order")
    pre = d[(d.nd.dt.date < admit) & (d.Encounter_Type == "Outpatient")]
    if pre.empty or (admit - pre.nd.max().date()).days > 365:
        add("no outpatient visit within 12 months before admission")
    if re.search(r"[Hh]ospital day \d", " ".join(notes.Note_Text)):
        add("'hospital day N' wording present")

    # Identifiers in every note, and name/title consistent with sex.
    last, first = [s.strip().title() for s in p["Name"].split(",")]
    for _, r in notes.iterrows():
        t = r.Note_Text
        if str(p["MRN"]) not in t or p["Patient_ID"] not in t or r.Encounter_ID not in t or last.lower() not in t.lower():
            add(f"{r.Note_Type}: missing name/MRN/patient ID/encounter ID")
            break
    if NAME_SEX.get(first, sex) != sex:
        add(f"first name {first} inconsistent with sex {sex}")
    title = "Mr." if sex == "M" else "Ms."
    wrong_title = "Ms." if sex == "M" else "Mr."
    if f"{wrong_title} {last}" in " ".join(notes.Note_Text):
        add("courtesy title inconsistent with sex")

    by = {t: g for t, g in notes.groupby("Note_Type")}
    empty = pd.DataFrame(columns=["Note_Text", "Note_Date", "Encounter_Type"])
    for t in ("ED Note", "H&P Note", "Discharge Summary", "Outpatient PCP Visit"):
        if t not in by:
            add(f"missing {t}")
    if issues and any(i.startswith("missing") for i in issues):
        return issues
    hp = by["H&P Note"].Note_Text.iloc[0]
    ed = by["ED Note"].Note_Text.iloc[0]
    ds = by["Discharge Summary"].Note_Text.iloc[0]
    af = "atrial fibrillation" in p["Comorbidities"]
    if sglt2_missing and "SGLT2 inhibitor deferred" not in ds:
        add("SGLT2i-eligible but not prescribed and no documented deferral")
    if "MRA deferred" in ds and "spironolactone" in p["Discharge_Meds"]:
        add("MRA documented as deferred but on discharge list")

    for label, t in (("H&P", hp), ("ED", ed)):
        if f"heart rate {p['HR_bpm']}, blood pressure {p['BP_mmHg']}" not in t or p["SpO2"] not in t:
            add(f"{label}: vitals differ from Patients row")
        if num(r"BNP (\d+)", t, int) != p["BNP_pg_mL"]:
            add(f"{label}: BNP differs")
        if num(r"potassium (\d\.\d)", t) != p["Potassium_mEq_L"]:
            add(f"{label}: K differs")
        if num(r"creatinine (\d\.\d) \(baseline", t) != p["Creatinine_baseline"]:
            add(f"{label}: admission Cr differs")
        if ("atrial fibrillation" in t.split("ECG showed")[1][:40] if "ECG showed" in t else False) != af:
            add(f"{label}: ECG rhythm vs AF status")
    if f"EF {p['EF_pct']}%" not in hp or f"HbA1c was {p['HbA1c_pct']}%" not in hp:
        add("H&P: EF or HbA1c differs")
    if num(r"hemoglobin (\d+\.\d)", hp) != p["Hemoglobin_g_dL"] or num(r"labs showed sodium (\d+)", hp, int) != p["Sodium_mEq_L"]:
        add("H&P: Hgb or Na differs")
    allergy_ok = ("No known drug allergies" in hp) if p["Allergies"] == "NKDA" else (f"allergic to {p['Allergies']}" in hp)
    if not allergy_ok:
        add("H&P: allergies differ")
    if ("irregularly irregular" in hp) != af:
        add("H&P: heart rhythm exam vs AF")
    if "S3" in hp and not p["HF_Type"].startswith("HFrEF"):
        add("H&P: S3 in non-HFrEF")
    if ("Q waves" in hp) != ("prior MI" in p["Comorbidities"]):
        add("H&P: Q waves vs prior MI")
    vte = ("apixaban" if "apixaban" in p["Home_Meds"] else "heparin" if p["eGFR_baseline"] < 30 else "enoxaparin")
    vte_line = re.search(r"VTE prophylaxis ([^.]+(?:\.\d[^.]*)?)\.", hp)
    if not vte_line or vte not in vte_line.group(1):
        add("H&P: VTE prophylaxis choice")
    if "home beta-blocker" in hp and not re.search(r"carvedilol|metoprolol", p["Home_Meds"]):
        add("H&P: continues a beta-blocker not on home list")
    gain = num(r"weight gain of (?:about |approximately |roughly )?(\d+) kg", hp, int)
    if gain is None or abs(gain - (p["Weight_kg"] - p["Discharge_Weight_kg"])) > 1.5:
        add("H&P: weight gain vs in-hospital loss")
    if num(r"weight is (\d+(?:\.\d)?) kg", hp) != p["Weight_kg"]:
        add("H&P: admission weight differs")

    # Discharge summary numbers
    if num(r"Creatinine peaked at (\d\.\d)", ds) != p["Creatinine_peak"]:
        add("DS: peak Cr differs")
    if num(r"improved to (\d\.\d) by discharge", ds) != p["Discharge_Creatinine"]:
        add("DS: discharge Cr differs")
    if num(r"discharge potassium was (\d\.\d)", ds) != p["Discharge_Potassium"]:
        add("DS: discharge K differs")
    w = re.search(r"weight fell from (\d+(?:\.\d)?) kg to (\d+\.\d) kg \((\d+\.\d) kg\)", ds)
    net = num(r"net negative (\d+\.\d) L", ds)
    if not w or float(w.group(2)) != p["Discharge_Weight_kg"] or abs(float(w.group(1)) - float(w.group(2)) - float(w.group(3))) > 0.11:
        add("DS: weight change differs")
    elif net is None or abs(net - float(w.group(3))) > 1.0:
        add("DS: net fluid vs weight loss")
    listed = re.search(r"discharge medications are (.*?)\.\n\n", ds, re.S)
    if not listed or meds_of(listed.group(1)) != dc:
        add("DS: discharge med list differs from Discharge_Meds")
    if ("ICD/CRT" in ds) != (p["EF_pct"] <= 35):
        add("DS: ICD/CRT follow-up vs EF")

    # Progress notes: one per day between admission and discharge
    prog = by.get("Progress Note")
    exp_days = [(admit + timedelta(days=i)).isoformat() for i in range(1, int(p["LOS_days"]))]
    daily_weights = set()
    if prog is None or list(prog.Note_Date) != exp_days:
        add("progress notes are not one per day of the stay")
    else:
        weights = [num(r"weight (?:this morning is )?(\d+\.\d) kg", t) for t in prog.Note_Text]
        crs = [num(r"creatinine (\d\.\d)", t) for t in prog.Note_Text]
        ks = [num(r"potassium (\d\.\d)", t) for t in prog.Note_Text]
        mgs = [num(r"magnesium (\d\.\d)", t) for t in prog.Note_Text]
        daily_weights = set(weights)
        for t, mg in zip(prog.Note_Text, mgs):
            if mg is not None and (mg < 2.0) != ("agnesium sulfate" in t):
                add(f"Mg {mg} vs magnesium repletion")
        if None in weights or None in crs or None in ks:
            add("progress note missing weight/Cr/K")
        else:
            if any(b > a for a, b in zip([p["Weight_kg"]] + weights, weights + [p["Discharge_Weight_kg"]])):
                add("daily weight increased during diuresis")
            if max([p["Creatinine_baseline"]] + crs + [p["Discharge_Creatinine"]]) != p["Creatinine_peak"]:
                add("daily Cr series does not match recorded peak")
            for t, k in zip(prog.Note_Text, ks):
                if "otassium chloride" in t and k >= 4.0:
                    add(f"KCl given with K {k}")
                if k < 4.0 and "otassium chloride" not in t:
                    add(f"K {k} below the 4.0 target and not repleted")

    # Nursing notes: weights belong to the documented daily series.
    allowed = daily_weights | {float(p["Weight_kg"]), float(p["Discharge_Weight_kg"])}
    for t in by.get("Nursing Note", empty).Note_Text:
        for m in re.finditer(r"weight (?:this morning )?(\d+(?:\.\d)?) kg", t):
            if float(m.group(1)) not in allowed:
                add(f"nursing weight {m.group(1)} not in daily weights")
    # Echo procedure note EF.
    for t in by.get("Procedure Note", empty).Note_Text:
        if f"LVEF of {p['EF_pct']}%" not in t:
            add("procedure note: echo EF differs")
    # Inpatient consult recommendations must match what was actually done at discharge.
    for t in by.get("Assessment & Plan Note", empty).Note_Text:
        for m in re.finditer(r"start ([a-z-]+ [\d.\-]+ mg [A-Za-z]+)", t):
            if m.group(1) not in p["Discharge_Meds"]:
                add(f"consult recommended {m.group(1)} but not on discharge list")
        if "inpatient diabetes team" in t:
            if ("adding insulin glargine" in t) != ("insulin glargine" in p["Discharge_Meds"]):
                add("diabetes consult glargine recommendation vs discharge")
    # Patient instructions after the hospital stay.
    for _, r in by.get("Patient Instructions", empty).iterrows():
        if r.Encounter_Type == "Inpatient":
            m = re.search(r"Your medicines now are: (.*?)\. ", r.Note_Text)
            if not m or meds_of(m.group(1)) != dc:
                add("patient instructions: med list differs from discharge")
            if num(r"weight when you left was (\d+\.\d) kg", r.Note_Text) != p["Discharge_Weight_kg"]:
                add("patient instructions: discharge weight differs")

    # Iron: treatment must match documented iron studies
    all_text = " ".join(notes.Note_Text)
    iron = re.search(r"ferritin (\d+) ng/mL and TSAT (\d+)%", all_text)
    deficient = bool(iron) and (int(iron.group(1)) < 100 or (int(iron.group(1)) < 300 and int(iron.group(2)) < 20))
    if "anemia" in p["Comorbidities"] and not iron:
        add("anemia without iron studies")
    if "ferric carboxymaltose" in ds and (not deficient or p["EF_pct"] > 49):
        add("IV iron without documented iron deficiency or EF > 49")
    if "started ferrous sulfate" in ds and not deficient:
        add("oral iron started without iron deficiency")
    if deficient and "ferric carboxymaltose" not in ds and "ferrous sulfate" not in p["Discharge_Meds"]:
        add("iron deficiency left untreated")

    # Telephone encounters
    for t in by.get("Telephone Encounter", empty).Note_Text:
        if "days after discharge" in t and f"discharge weight {p['Discharge_Weight_kg']:.1f} kg" not in t:
            add("HF call: discharge weight differs")
        if "BMP drawn after discharge" in t:
            if num(r"eGFR (\d+)", t, int) != egfr(num(r"creatinine (\d\.\d)", t), p["Age"], sex):
                add("lab call: eGFR vs Cr")
            if num(r"potassium (\d\.\d)", t) > 5.0:
                add("lab call: K > 5.0 without action")

    # Cardiology follow-up (+ letter to PCP from the same visit)
    cards = by.get("Cardiology Follow-up", empty)
    for t in cards.Note_Text:
        cur = re.search(r"current medications are (.*?)\. (?:He|She) is euvolemic", t)
        if not cur or meds_of(cur.group(1)) != dc:
            add("cardiology f/u: current meds differ from discharge list")
        k, cr = num(r"potassium (\d\.\d)", t), num(r"creatinine (\d\.\d)", t)
        g = num(r"eGFR (\d+)", t, int)
        sbp, hr = num(r"Blood pressure is (\d+)/", t, int), num(r"heart rate (\d+)", t, int)
        if g != egfr(cr, p["Age"], sex):
            add("cardiology f/u: eGFR vs Cr")
        plan_part = t.split("Today we will")[1] if "Today we will" in t else ""
        if "switch" in plan_part and "sacubitril-valsartan" in plan_part:
            if k > 5.0 or g < 30 or sbp < 100:
                add("ARNI switch with K/eGFR/SBP outside criteria")
            if "switch lisinopril" in plan_part and "36-hour" not in plan_part:
                add("ACEi -> ARNI switch without 36-hour washout")
        if re.search(r"increase (carvedilol|metoprolol)", plan_part) and (hr <= 70 or sbp < 100):
            add("beta-blocker uptitrated with HR <= 70 or SBP < 100")
        if re.search(r"start (losartan|spironolactone)", plan_part) and (k > 5.0 or g < 30 or sbp < 100):
            add("RAAS/MRA started at follow-up outside K/eGFR/SBP criteria")
        if re.search(r"start (losartan|spironolactone)", plan_part) and not p["HF_Type"].startswith("HFrEF"):
            add("HFrEF GDMT started in non-HFrEF patient")
        for lt in by.get("Letter", empty).Note_Text:
            if "Heart Failure Clinic" not in lt:
                continue
            if num(r"creatinine (\d\.\d)", lt) != cr or num(r"potassium (\d\.\d)", lt) != k:
                add("cardiology letter: labs differ from visit note")
    endo = by.get("Endocrinology Visit", empty)
    for t, nd in zip(endo.Note_Text, endo.Note_Date):
        visit = date.fromisoformat(nd)
        age_then = visit.year - dob.year - ((visit.month, visit.day) < (dob.month, dob.day))
        a1c = num(r"HbA1c (?:today )?is (\d+\.\d)%", t)
        goal = 8.0 if age_then >= 75 else 7.0
        if f"< {goal}%" not in t:
            add("endocrinology: HbA1c goal for age at visit")
        above = "above goal" in t
        if a1c is not None and above != (a1c >= goal):
            add(f"endocrinology: HbA1c {a1c} labelled {'above' if above else 'at'} goal {goal}")
        if "start semaglutide" in t and "linagliptin" in t.split("Sensation")[0] and "Stop linagliptin" not in t:
            add("semaglutide added on top of linagliptin")
        if "before admission" in t:
            old = num(r"from (\d+\.\d)% before admission", t)
            if old != p["HbA1c_pct"] or a1c > old:
                add("endocrinology: HbA1c trend")
            if "semaglutide" in t and p["HF_Type"].startswith("HFrEF"):
                add("semaglutide started in HFrEF")
            uacr = num(r"ratio is (\d+) mg/g", t, int)
            started_fu = any("start losartan" in x for x in cards.Note_Text)
            if uacr is not None and uacr >= 30 and not started_fu and \
                    not re.search(r"losartan|lisinopril|sacubitril", p["Discharge_Meds"]):
                add("albuminuria without RAAS inhibitor")
            if "empagliflozin" in t and "empagliflozin" not in p["Discharge_Meds"] and                     not any("start empagliflozin" in x for x in cards.Note_Text):
                add("endocrinology mentions empagliflozin not prescribed")
            for lt in by.get("Letter", empty).Note_Text:
                if "Endocrinology Clinic" in lt and num(r"was (\d+\.\d)%", lt) != a1c:
                    add("endocrinology letter: HbA1c differs from visit")

    pron = r"\b(he|his|him)\b" if sex == "F" else r"\b(she|her|hers)\b"
    for t in notes.Note_Text:
        if re.search(pron, t):
            add("wrong pronoun for patient sex")
            break
    return issues


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    x = pd.read_excel(path, sheet_name=None)
    patients, notes = x["Patients"], x["Encounters_Notes"]
    for col in ("Admit_Date", "DOB", "Discharge_Date"):
        patients[col] = patients[col].astype(str).str[:10]
    notes["Note_Date"] = notes["Note_Date"].astype(str).str[:10]
    rows = []
    for _, p in patients.iterrows():
        issues = audit_patient(p, notes[notes.Patient_ID == p.Patient_ID])
        rows.extend({"Patient_ID": p.Patient_ID, "Issue": i} for i in issues)
    print(f"Audited {len(patients)} patients, {len(notes)} notes in {path.name}")
    if not rows:
        print("No issues found.")
        return
    df = pd.DataFrame(rows)
    print(f"{df.Patient_ID.nunique()} patients with issues, {len(df)} issues:")
    print(df.Issue.str.replace(r"\d+(\.\d+)?", "#", regex=True).value_counts().to_string())
    print()
    print(df.head(40).to_string(index=False))


if __name__ == "__main__":
    main()
