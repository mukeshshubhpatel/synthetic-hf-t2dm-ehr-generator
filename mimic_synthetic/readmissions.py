"""Readmissions within one year of the index heart failure stay.

Counts, timing, length of stay and reasons follow MIMIC-IV aggregates in mimic_targets.json.
Each readmission starts from the patient's state at the previous discharge (medications,
weight, creatinine), and its notes, labs and medication changes follow the same rules as the
index stay: eGFR-based metformin and apixaban dosing, the furosemide ladder, and insulin
changes only when the patient is on insulin.
"""
from __future__ import annotations

import random
import re
from datetime import date, timedelta

import EHR_synth_dec_1_v2 as g

FURO_LADDER = ["furosemide 20 mg daily", "furosemide 40 mg daily", "furosemide 40 mg BID", "furosemide 80 mg BID",
               "furosemide 120 mg BID"]

# Reasons the note writer can describe. "Other" in MIMIC is split across common non-cardiac causes.
REASON_MAP = {
    "Heart failure": ["Heart failure"], "Fall or injury": ["Fall"], "Diabetes complication": ["Diabetes"],
    "Sepsis or UTI": ["UTI"], "Acute kidney injury": ["AKI"], "Arrhythmia": ["AF RVR"],
    "Coronary event": ["Chest pain"], "Pneumonia": ["Pneumonia"], "GI bleed": ["GI bleed"],
    "COPD or asthma exacerbation": ["COPD"], "Other": ["Cellulitis", "Syncope", "Gastroenteritis", "Hyperkalemia"],
}


def step_furosemide(meds: list[str], up: bool) -> tuple[list[str], str | None]:
    cur = next(m for m in meds if g.drug(m) == "furosemide")
    i = FURO_LADDER.index(cur) if cur in FURO_LADDER else 1
    j = min(i + 1, len(FURO_LADDER) - 1) if up else max(i - 1, 0)
    if j == i:
        return meds, None
    new = FURO_LADDER[j]
    return [new if m == cur else m for m in meds], f"{cur} -> {new}"


def replay_followups(meds: list[str], notes: list[tuple], before: date) -> tuple[list[str], list[str]]:
    """Apply medication changes documented in follow-up visits dated before `before`.
    Returns (meds, log). Uses the wording of the v2 cardiology and endocrinology follow-up notes."""
    meds, log = list(meds), []
    for note_type, _, when, text in sorted(notes, key=lambda n: n[2]):
        if when >= before:
            continue
        if note_type == "Cardiology Follow-up":
            m = re.search(r"Today we will (.*?)\. Repeat BMP", text)
            for step in (m.group(1).split("; and ") if m else []):
                if (mm := re.match(r"increase (.+?) to (.+?) \(", step)) and mm.group(1) in meds:
                    meds[meds.index(mm.group(1))] = mm.group(2)
                elif (mm := re.match(r"switch (.+?) to (sacubitril-valsartan 24-26 mg BID)", step)) and mm.group(1) in meds:
                    meds[meds.index(mm.group(1))] = mm.group(2)
                elif mm := re.match(r"start (.+?) \(", step):
                    if not g.has(meds, g.drug(mm.group(1))):
                        meds.append(mm.group(1))
                else:
                    continue
                log.append(f"{when.isoformat()} cardiology: {step.split(' (')[0]}")
        elif note_type == "Endocrinology Visit":
            if "start semaglutide" in text and not g.has(meds, "semaglutide"):
                dose = "0.5" if (before - when).days >= 28 else "0.25"
                meds.append(f"semaglutide {dose} mg SC weekly")
                log.append(f"{when.isoformat()} endocrinology: start semaglutide")
            if "Stop linagliptin" in text and g.has(meds, "linagliptin"):
                meds = [x for x in meds if g.drug(x) != "linagliptin"]
                log.append(f"{when.isoformat()} endocrinology: stop linagliptin")
            if "start insulin glargine 10 units nightly" in text and not any("glargine" in x for x in meds):
                meds.append("insulin glargine 10 units nightly")
                log.append(f"{when.isoformat()} endocrinology: start insulin glargine")
    return meds, log


def drop_finished_courses(meds: list[str], start: date, today: date) -> list[str]:
    """Remove fixed-length courses (e.g. 'x7 days') that ended before today."""
    out = []
    for m in meds:
        mm = re.search(r"x(\d+) days", m)
        if mm and (today - start).days > int(mm.group(1)):
            continue
        out.append(m)
    return out


def held_text(meds: list[str]) -> str:
    held = ["furosemide"] + [g.drug(m) for m in meds if g.drug(m) in
                             ("losartan", "lisinopril", "sacubitril-valsartan", "spironolactone", "empagliflozin", "metformin")]
    return (", ".join(held[:-1]) + " and " + held[-1]) if len(held) > 1 else held[0]


def pick_reason(rng: random.Random, t: dict, meds: list[str], comorbid: list[str]) -> str:
    dist = t["readmission_reason"]
    for _ in range(50):
        group = rng.choices(list(dist), list(dist.values()))[0]
        if group == "Other (small cells pooled)":
            continue
        r = rng.choice(REASON_MAP[group])
        if r == "COPD" and "COPD" not in comorbid:
            continue
        if r == "AF RVR" and "atrial fibrillation" not in comorbid:
            continue
        if r == "Chest pain" and "CAD" not in comorbid:
            continue
        if r == "Hyperkalemia" and not g.has(meds, "spironolactone", "losartan", "lisinopril", "sacubitril-valsartan"):
            continue
        return r
    return "Heart failure"


def schedule(rng: random.Random, t: dict, index_dc: date, n: int, los_q: dict, quantile,
             first_gap: float | None = None) -> list[tuple[date, int]]:
    """(admit date, LOS) for up to n readmissions inside 365 days of the index discharge."""
    limit = index_dc + timedelta(days=365)
    out, prev_dc = [], index_dc
    for k in range(n):
        room = (limit - prev_dc).days
        if room < 6:
            break
        gap = int(round(first_gap if k == 0 and first_gap is not None
                        else quantile(rng, t["days_to_first_readmission"], 2, 365)))
        if k > 0 or gap >= room:
            gap = gap if gap < room else rng.randint(3, max(3, room - 3))
        admit = prev_dc + timedelta(days=max(2, gap))
        los = max(1, int(round(quantile(rng, los_q, 1, 10))))
        if admit + timedelta(days=los) > limit:
            break
        out.append((admit, los))
        prev_dc = admit + timedelta(days=los)
    return out


def readmission(p: dict, state: dict, k: int, admit: date, los: int, reason: str, dispo: str,
                rng: random.Random, w: dict) -> tuple[dict, dict]:
    """Return (encounter with notes, admission row) and update state (meds, weight, cr) in place."""
    dob = date.fromisoformat(p["DOB"])
    age = g.age_at(dob, admit)
    days_out = (admit - state["dc_date"]).days
    state["meds"] = drop_finished_courses(state["meds"], state["dc_date"], admit)
    meds = list(state["meds"])
    base_cr, dry = state["cr"], state["weight"]
    on_insulin = any("glargine" in m for m in meds)
    if reason == "Diabetes":
        reason = "Hypoglycemia" if on_insulin and rng.random() < 0.5 else "Hyperglycemia"
    cr = round(base_cr * {"AKI": rng.uniform(1.6, 2.2), "Heart failure": rng.uniform(1.0, 1.25),
                          "Gastroenteritis": rng.uniform(1.2, 1.5), "UTI": rng.uniform(1.0, 1.3)}.get(reason, rng.uniform(0.95, 1.1)), 1)
    cr_dc = round(max(base_cr, cr * (0.75 if reason in ("AKI", "Gastroenteritis") else 0.92)), 1)
    cr_dc = round(min(cr_dc, base_cr + 0.3), 1)
    age_dc = g.age_at(dob, admit + timedelta(days=los))  # a birthday can fall inside the stay
    gfr_dc = g.egfr(cr_dc, age_dc, p["Sex"])
    k_adm = round(rng.uniform(5.8, 6.6), 1) if reason == "Hyperkalemia" else round(rng.uniform(3.7, 5.0), 1)
    gain = round(rng.uniform(2.5, 6.0), 1) if reason == "Heart failure" else round(rng.uniform(-1.5, 1.0), 1)
    w_adm = round(dry + gain, 1)
    loss = round(rng.uniform(gain * 0.7, gain), 1) if reason == "Heart failure" else (1.0 if reason in ("AKI", "Gastroenteritis") else 0.0)
    w_dc = round(w_adm - loss if reason == "Heart failure" else w_adm + loss, 1)
    hr = rng.randint(118, 142) if reason == "AF RVR" else rng.randint(66, 104)
    sbp = rng.randint(92, 108) if reason in ("AKI", "Gastroenteritis", "Syncope", "GI bleed") else rng.randint(118, 162)
    glucose = rng.randint(42, 58) if reason == "Hypoglycemia" else rng.randint(420, 560) if reason == "Hyperglycemia" else rng.randint(110, 240)
    base_hgb = state["hgb"]
    hgb = round(rng.uniform(6.8, 7.9), 1) if reason == "GI bleed" else round(base_hgb + rng.uniform(-0.6, 0.4), 1)
    changes: list[str] = []
    # IV loop diuretic: at least the home oral dose given IV (DOSE trial range), one value for every note.
    home_furo = next((m for m in meds if g.drug(m) == "furosemide"), "furosemide 40 mg daily")
    iv_furo = max(40, int(re.search(r"(\d+) mg", home_furo).group(1)))

    if reason == "Heart failure":
        meds, ch = step_furosemide(meds, up=True)
        if ch:
            changes.append(f"furosemide increased ({ch})")
        if not g.has(meds, "empagliflozin") and gfr_dc >= 20:
            meds.append("empagliflozin 10 mg daily")
            changes.append("empagliflozin 10 mg daily started (SGLT2 inhibitor for heart failure and diabetes)")
    elif reason in ("AKI", "Gastroenteritis"):
        meds, ch = step_furosemide(meds, up=False)
        if ch:
            changes.append(f"furosemide reduced ({ch}) for volume depletion")
    elif reason == "Hyperkalemia" and g.has(meds, "spironolactone"):
        meds = [m for m in meds if g.drug(m) != "spironolactone"]
        changes.append("spironolactone stopped for hyperkalemia")
    elif reason == "Hypoglycemia":
        meds = [("insulin glargine 6 units nightly" if "glargine" in m else m) for m in meds]
        changes.append("insulin glargine reduced to 6 units nightly")
    elif reason == "Hyperglycemia":
        if on_insulin:
            meds = [("insulin glargine 16 units nightly" if "glargine" in m else m) for m in meds]
            changes.append("insulin glargine increased to 16 units nightly")
        else:
            meds.append("insulin glargine 10 units nightly")
            changes.append("insulin glargine 10 units nightly started")
    elif reason == "GI bleed":
        if g.has(meds, "aspirin"):
            meds = [m for m in meds if g.drug(m) != "aspirin"]
            changes.append("aspirin stopped after the bleed")
        meds.append("pantoprazole 40 mg BID")
        changes.append("pantoprazole 40 mg BID started for 8 weeks")
        if g.has(meds, "apixaban"):
            changes.append("apixaban held during the bleed; resume 7 days after the endoscopy if there is no further "
                           "bleeding (GI and cardiology agree)")
    # Renal dosing at this discharge (same rules as the index stay).
    met = g.metformin_for(gfr_dc)
    for m in list(meds):
        if g.drug(m) == "metformin" and met != m:
            if met is None:
                meds[meds.index(m)] = "linagliptin 5 mg daily"
                changes.append(f"metformin stopped (eGFR {gfr_dc}); linagliptin 5 mg daily started")
            else:
                meds[meds.index(m)] = met
                changes.append(f"metformin changed to {met} (eGFR {gfr_dc})")
        if g.drug(m) == "apixaban":
            right = g.apixaban_for(age_dc, w_dc, cr_dc)
            if right != m:
                meds[meds.index(m)] = right
                changes.append(f"apixaban changed to {right} (dose-reduction criteria)")
        if g.drug(m) == "empagliflozin" and gfr_dc < 20:
            meds.remove(m)
            changes.append(f"empagliflozin stopped (eGFR {gfr_dc} < 20)")

    dc_date = admit + timedelta(days=los)
    hf = p["HF_Type"]
    src = ("from the skilled nursing facility" if state["dispo"] in ("SKILLED NURSING FACILITY", "REHAB") and days_out <= 21
           else rng.choice(["via EMS", "brought by family", "on referral from clinic"]))
    story = {
        "Heart failure": (f"recurrent dyspnea, orthopnea and a {gain} kg weight gain over {rng.randint(4, 10)} days",
                          f"BNP {rng.randint(700, 2400)}, chest x-ray with vascular congestion",
                          f"diuresed with furosemide {iv_furo} mg IV q12h, net negative "
                          f"{round(loss * 0.9 + rng.uniform(0, 0.6), 1)} L",
                          "Acute on chronic heart failure"),
        "AKI": (f"poor oral intake, lightheadedness and low urine output for {rng.randint(2, 5)} days",
                f"creatinine {cr} from a baseline of {base_cr}, bland urinalysis",
                f"{held_text(state['meds'])} held and IV fluids given cautiously, creatinine improved to {cr_dc}",
                "Acute kidney injury, prerenal"),
        "Gastroenteritis": (f"vomiting and diarrhea for {rng.randint(2, 4)} days with poor intake",
                            f"creatinine {cr} from a baseline of {base_cr}, stool studies negative",
                            f"diuretic held, oral and cautious IV hydration, creatinine improved to {cr_dc}",
                            "Viral gastroenteritis with volume depletion"),
        "UTI": ("dysuria, urinary frequency and a low-grade fever", "pyuria on urinalysis, urine culture grew E. coli",
                "treated with ceftriaxone then oral cephalexin; SGLT2 inhibitor continued with hygiene counseling",
                "Acute cystitis"),
        "Pneumonia": ("cough with yellow sputum, fever and pleuritic chest pain",
                      "right lower lobe consolidation on chest x-ray, procalcitonin elevated",
                      "treated with ceftriaxone and azithromycin, transitioned to oral amoxicillin-clavulanate",
                      "Community-acquired pneumonia"),
        "COPD": ("wheezing and increased sputum after a viral illness", "no consolidation on chest x-ray, BNP near baseline",
                 "treated with nebulized bronchodilators, prednisone 40 mg for 5 days and doxycycline",
                 "COPD exacerbation"),
        "AF RVR": (f"palpitations and dyspnea, heart rate {hr} in atrial fibrillation",
                   "TSH normal, troponin flat", "rate controlled with IV metoprolol, then the home beta-blocker; anticoagulation continued",
                   "Atrial fibrillation with rapid ventricular response"),
        "Chest pain": ("substernal chest pressure at rest lasting 20 minutes", "serial hs-troponin flat, ECG without new ischemia",
                       "observed on telemetry, stress testing showed no new ischemia", "Chest pain, acute coronary syndrome ruled out"),
        "GI bleed": (f"melena for {rng.randint(1, 3)} days and fatigue", f"hemoglobin {hgb}, BUN elevated",
                     "transfused 1 unit of packed red cells; endoscopy found a gastric ulcer treated endoscopically; "
                     "started pantoprazole 40 mg BID", "Upper GI bleed from a gastric ulcer"),
        "Fall": ("a mechanical fall at home with right hip pain", "hip and pelvis x-rays without fracture, head CT negative",
                 "pain controlled, PT and OT evaluated, orthostatic vitals negative", "Mechanical fall without fracture"),
        "Syncope": ("a brief loss of consciousness after standing", "orthostatic vitals positive, telemetry without arrhythmia",
                    "gentle hydration and diuretic dose reviewed", "Orthostatic syncope"),
        "Cellulitis": ("redness, warmth and swelling of the left lower leg", "no abscess on ultrasound, venous duplex negative",
                       "treated with IV cefazolin then oral cephalexin", "Left lower extremity cellulitis"),
        "Hyperkalemia": (f"weakness and a potassium of {k_adm} on routine labs", "ECG with peaked T waves",
                         "treated with IV calcium, insulin with dextrose and a potassium binder", "Hyperkalemia"),
        "Hypoglycemia": (f"confusion with a fingerstick glucose of {glucose}", "no infection found",
                         "treated with IV dextrose; glucose stable on a lower basal dose", "Hypoglycemia on insulin"),
        "Hyperglycemia": (f"polyuria, thirst and a glucose of {glucose}", "anion gap normal, no ketones",
                          "treated with IV fluids and insulin, then a basal insulin regimen", "Hyperglycemia without DKA"),
    }[reason]
    if reason == "Hyperglycemia":
        meds_needed = [m for m in meds if g.drug(m) == "empagliflozin"]
        if meds_needed:
            story = (story[0], story[1] + "; empagliflozin held on admission and resumed at discharge", story[2], story[3])
    if reason == "UTI" and not g.has(meds, "empagliflozin"):
        story = (story[0], story[1], "treated with ceftriaxone then oral cephalexin", story[3])

    plan_now = {
        "Heart failure": f"IV furosemide {iv_furo} mg q12h, strict intake and output, daily weights",
        "AKI": f"hold {held_text(state['meds'])}, give IV fluids cautiously and recheck creatinine in the morning",
        "Gastroenteritis": "hold furosemide, encourage oral fluids with cautious IV hydration, check stool studies",
        "UTI": "IV ceftriaxone pending urine culture",
        "Pneumonia": "IV ceftriaxone and azithromycin, blood and sputum cultures",
        "COPD": "scheduled nebulized bronchodilators, prednisone 40 mg daily and doxycycline",
        "AF RVR": "IV metoprolol for rate control, then the home beta-blocker; continue anticoagulation",
        "Chest pain": "serial troponins on telemetry and stress testing if negative",
        "GI bleed": "hold anticoagulant and antiplatelet agents, IV pantoprazole, transfuse for hemoglobin < 7, GI consult",
        "Fall": "pain control, PT and OT evaluation, orthostatic vitals",
        "Syncope": "telemetry, orthostatic vitals and gentle hydration",
        "Cellulitis": "IV cefazolin and leg elevation",
        "Hyperkalemia": "IV calcium, insulin with dextrose and a potassium binder, repeat potassium in 2 hours",
        "Hypoglycemia": "dextrose infusion, hourly fingersticks overnight and a lower basal insulin dose",
        "Hyperglycemia": "IV fluids and an insulin infusion, then basal-bolus insulin",
    }[reason]
    if reason == "GI bleed" and not g.has(state["meds"], "apixaban", "aspirin"):
        plan_now = "IV pantoprazole, transfuse for hemoglobin < 7, GI consult"
    he, his, He, him = w["he"], w["his"], w["He"], w["him"]
    hx = f"{hf} (EF {p['EF_pct']}%), T2DM, {', '.join(c for c in p['_comorbid'] if c != 'T2DM')}"
    n_prior = k  # readmission number k means k earlier stays after the index admission
    meds_line = g.med_list(state["meds"])
    ed = (f"{w['ref']} is {'an' if str(age).startswith('8') or age in (11, 18) else 'a'} {age}-year-old {w['man']} with {hx}, discharged {days_out} days ago after a "
          f"{'heart failure' if n_prior == 1 else 'recent'} admission, who presents {src} with {story[0]}. "
          f"Vitals: heart rate {hr}, blood pressure {sbp}/{int(sbp * 0.58)}, saturating "
          f"{rng.choice(['90% on 2 L NC', '92% on 2 L NC']) if reason == 'Heart failure' else rng.choice(['91% on 2 L NC', '93% on 2 L NC']) if reason in ('Pneumonia', 'COPD') else rng.choice(['95% RA', '96% RA', '97% RA', '98% RA'])}, "
          f"weight {w_adm} kg (discharge weight {dry} kg). Labs: creatinine {cr} (eGFR {g.egfr(cr, age, p['Sex'])}), "
          f"potassium {k_adm}, glucose {glucose}, hemoglobin {hgb}. Work-up: {story[1]}. Admitted to hospital medicine.")
    hp = (f"{w['ref']} is readmitted {days_out} days after discharge with {story[0]}. {his.capitalize()} medications at "
          f"home are {meds_line}. On exam {he} "
          f"{'has elevated JVP, bibasilar crackles and 2+ leg edema' if reason == 'Heart failure' else 'is euvolemic with no edema' if reason not in ('AKI', 'Gastroenteritis', 'Syncope') else 'has dry mucous membranes and flat neck veins'}. "
          f"Assessment: {story[3].lower()} in a patient with {hf} and T2DM. Plan: {plan_now}; "
          f"monitor creatinine, potassium and glucose daily; continue home medications unless noted.")
    progress = []
    for d in range(1, los):
        day = admit + timedelta(days=d)
        frac = d / los
        progress.append(("Progress Note", "Hospital Medicine", day,
                         f"Hospital day {d + 1} for {story[3].lower()}. {He} feels "
                         f"{'better' if frac > 0.4 else 'about the same'} today. Weight "
                         f"{round(w_adm + (w_dc - w_adm) * frac, 1)} kg, creatinine {round(cr + (cr_dc - cr) * frac, 1)}, "
                         f"potassium {round(k_adm + (4.3 - k_adm) * frac, 1) if reason == 'Hyperkalemia' else round(rng.uniform(3.9, 4.8), 1)}. "
                         f"Continue the current plan."))
    place = {"HOME": "home", "HOME HEALTH CARE": "home with home health services",
             "SKILLED NURSING FACILITY": "a skilled nursing facility", "REHAB": "an acute rehabilitation unit"}[dispo]
    change_text = ("Medication changes: " + "; ".join(changes) + ".") if changes else "No medication changes were made."
    dcs = (f"{w['ref']} was readmitted on {admit.isoformat()} and discharged on {dc_date.isoformat()} after a {los}-day stay. "
           f"Principal diagnosis: {story[3]}. Hospital course: {story[2]}. Discharge weight {w_dc} kg, creatinine "
           f"{cr_dc} (eGFR {gfr_dc}). {change_text} Discharge medications are {g.med_list(meds)}. {He} is discharged to "
           f"{place}, with heart failure clinic follow-up in 7-14 days and a BMP within 1 week.")
    if p.get("Interpreter_Needed") == "Yes":
        lang = state.get("language_name", p["Language"])
        ed = f"History was obtained with a {lang} medical interpreter. " + ed
        hp = f"History was obtained with a {lang} medical interpreter. " + hp
    notes = ([("ED Note", "Emergency Medicine", admit, ed), ("H&P Note", "Hospital Medicine", admit, hp)]
             + progress + [("Discharge Summary", "Hospital Medicine", dc_date, dcs)])
    row = {"Patient_ID": p["Patient_ID"], "Admission_Number": k + 1, "Admission_Kind": "Readmission",
           "Admit_Date": admit.isoformat(), "Discharge_Date": dc_date.isoformat(), "LOS_days": los,
           "Days_Since_Prior_Discharge": days_out, "Within_30d_of_Prior": "Yes" if days_out <= 30 else "No",
           "Reason": story[3], "Reason_Group": reason, "Admit_Weight_kg": w_adm, "Discharge_Weight_kg": w_dc,
           "Admit_Creatinine": cr, "Discharge_Creatinine": cr_dc, "Discharge_eGFR": gfr_dc,
           "Discharge_Location": dispo, "Home_Meds_at_Admit": "; ".join(state["meds"]),
           "Medication_Changes": "; ".join(changes),
           "Discharge_Meds": "; ".join(meds)}
    state.update(meds=meds, cr=cr_dc, weight=w_dc, dc_date=dc_date, dispo=dispo,
                 hgb=round(max(hgb, 8.0) if reason == "GI bleed" else state["hgb"], 1))
    return {"date": admit, "type": "Inpatient", "notes": notes}, row
