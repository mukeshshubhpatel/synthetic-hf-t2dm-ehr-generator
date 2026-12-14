"""Clinical and synthetic-identity verification of every note and every hospital stay.

Independent of the generator: it reads only the workbook and re-derives each fact from
the text. Findings are ERROR (clinically wrong or internally inconsistent) or WARN
(unusual and worth a look). Checks:

  Identity    no real-world identifiers (clinician names, phone numbers, emails, URLs,
              addresses, SSNs, named facilities); no famous-person names; unique MRNs and
              names; every patient flagged synthetic
  Patient     age vs DOB in every note, courtesy title vs sex, interpreter documented for
              non-English speakers (and not for English speakers), family member vs
              marital status, BMI vs height and weight
  Vitals      HR, BP (SBP > DBP), RR, SpO2, temperature and weight in physiologic ranges
  Labs        potassium, sodium, creatinine, glucose, hemoglobin in plausible ranges;
              every "creatinine X (eGFR Y)" recomputed with CKD-EPI 2021 at the note date
  Medications every medication list in every note: known drugs, daily dose within label
              maximum, no duplicate classes, no NSAIDs, no aspirin + apixaban without
              ASCVD, metformin / SGLT2i / MRA vs eGFR, apixaban dose criteria at each
              discharge, beta-blocker for HFrEF at discharge, no spironolactone with
              potassium chloride, no DPP-4i with GLP-1 RA
  Follow-up   timing of each post-discharge contact against the index discharge, none
              inside a hospital stay or after the first readmission
  Stays       dates and LOS, no overlap, readmissions within 365 days, medications carried
              from one stay to the next, and each readmission reason matched by its
              vitals, labs and history
  Realistic   the realistic Note_Text against Note_Text_Clean, note by note: every number,
  text        date, medication item, drug name and negation carried through; age, sex, MRN,
              DOB, encounter numbers and dates of service match the structured data; no other
              patient's identifiers; every clinician on the fictional roster; phone numbers
              only in the 555-0100 to 555-0199 range; PHI annotations exact and complete

Clinical checks read Note_Text_Clean when present (the realistic text is checked against it).

Usage: python verify_all_clinical.py mimic_synthetic_50patients.xlsx
Writes clinical_verification_<file>.xlsx next to the workbook.
"""
from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import EHR_synth_dec_1_v2 as g  # noqa: E402  (only for the CKD-EPI formula, dosing tables and label maxima)

KNOWN = {"furosemide", "atorvastatin", "aspirin", "metformin", "linagliptin", "carvedilol", "metoprolol", "losartan",
         "lisinopril", "sacubitril-valsartan", "amlodipine", "spironolactone", "apixaban", "empagliflozin", "allopurinol",
         "tiotropium", "albuterol", "ferrous", "insulin", "potassium", "semaglutide", "pantoprazole"}
RAAS = {"losartan", "lisinopril", "sacubitril-valsartan"}
BB = {"carvedilol", "metoprolol"}
ASCVD = ("CAD", "prior MI", "PAD", "prior stroke")
NSAID = re.compile(r"\b(ibuprofen|naproxen|diclofenac|meloxicam|celecoxib)\b[^.]*\b(daily|BID|TID|PRN)\b", re.I)
LIST_RE = re.compile(r"(?:[Dd]ischarge medications are|medications at home are|current medications are|"
                     r"[Hh]e takes|[Ss]he takes|medicines now are:|medicine list is|medications are) (.+?)\.(?:\s|$)")
FAMOUS = {"Washington, George", "Jefferson, Thomas", "Adams, John", "Jackson, Michael", "Jackson, Andrew",
          "Brown, James", "Jordan, Michael", "Lincoln, Abraham", "King, Martin", "Green, Al", "Jackson, Janet",
          "Jackson, Jesse", "Turner, Tina", "Robinson, Jackie", "Carter, Jimmy", "Smith, Will", "Washington, Denzel",
          "Williams, Serena", "Taylor, Elizabeth", "Simmons, Richard", "Brooks, Garth", "Murphy, Eddie",
          "Wilson, Woodrow", "Walker, Alice", "Morgan, Tracy", "Evans, Chris", "Parker, Charlie"}
IDENTIFIERS = {
    "clinician name": r"\bDr\.? [A-Z][a-z]+", "phone number": r"\(?\b\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b",
    "email": r"\b\S+@\S+\.[a-z]{2,}\b", "web link": r"https?://|www\.", "SSN": r"\b\d{3}-\d{2}-\d{4}\b",
    "street address": r"\b\d{1,5} [A-Z][a-z]+ (Street|St|Avenue|Ave|Road|Rd|Blvd|Lane|Drive)\b",
    "named facility": r"\b[A-Z][a-z]+ (Hospital|Medical Center|Health System|Infirmary)\b",
    "real institution": r"\b(Beth Israel|Mass General|Brigham|Mayo Clinic|Cleveland Clinic|Johns Hopkins|Temple University)\b",
}
MON = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov",
                                   "Dec"], 1)}
DATE_PATS = [
    (r"\b(\d{4})-(\d{2})-(\d{2})\b", lambda m: date(int(m[1]), int(m[2]), int(m[3]))),
    (r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", lambda m: date(int(m[3]), int(m[1]), int(m[2]))),
    (r"\b(\d{1,2})/(\d{1,2})/(\d{2})\b", lambda m: date(2000 + int(m[3]), int(m[1]), int(m[2]))),
    (r"\b(\d{1,2})-([A-Z][a-z]{2})-(\d{4})\b", lambda m: date(int(m[3]), MON[m[2]], int(m[1]))),
    (r"\b([A-Z][a-z]{2}) (\d{1,2}), (\d{4})\b", lambda m: date(int(m[3]), MON[m[1]], int(m[2]))),
]
BRANDS = {"lasix": "furosemide", "eliquis": "apixaban", "jardiance": "empagliflozin",
          "entresto": "sacubitril-valsartan", "toprol xl": "metoprolol succinate", "coreg": "carvedilol",
          "lipitor": "atorvastatin", "aldactone": "spironolactone", "tradjenta": "linagliptin",
          "ozempic": "semaglutide", "lantus": "insulin glargine", "spiriva": "tiotropium", "protonix": "pantoprazole",
          "kcl": "potassium chloride", "asa": "aspirin"}
NEG = r"\b(no|not|denies|denied|without|never|none|negative)\b"
ID_LINE = re.compile(r"^.{0,200}?ENC-\d+\)?\.?[ \t]*(?:--|:)?\s*", re.S)
FOLLOWUP_WINDOWS = {  # days after the index discharge, from the v2 engine's design
    "hf_call": (2, 3), "lab_call": (5, 7), "Cardiology Follow-up": (7, 14), "pcp_fu": (16, 30),
    "Endocrinology Visit": (80, 100),
}


class Findings:
    def __init__(self):
        self.rows = []

    def add(self, sev, pid, where, area, msg):
        self.rows.append({"Severity": sev, "Patient_ID": pid, "Where": where, "Area": area, "Finding": msg})


def meds_of(text: str) -> list[list[str]]:
    return [[m.strip() for m in grp.split("; ") if m.strip()] for grp in LIST_RE.findall(text)]


def check_med_list(F, pid, where, meds, p, gfr=None, k=None, ctx="note", hf_type=None, age=None, weight=None, cr=None):
    names = [g.drug(m) for m in meds]
    if any(re.search(r"\b(ibuprofen|naproxen|diclofenac|meloxicam|celecoxib)\b", m, re.I) for m in meds):
        F.add("ERROR", pid, where, "Medication", "NSAID on a medication list")
    for m, n in zip(meds, names):
        if n not in KNOWN:
            F.add("ERROR", pid, where, "Medication", f"unrecognized medication entry '{m}'")
    for n, mg in g.daily_doses([m for m in meds if g.drug(m) in g.MAX_DAILY_MG]).items():
        if mg > g.MAX_DAILY_MG.get(n, 1e9):
            F.add("ERROR", pid, where, "Medication", f"{n} {mg:g} mg/day exceeds label maximum {g.MAX_DAILY_MG[n]} mg")
    if sum(n in RAAS for n in names) > 1:
        F.add("ERROR", pid, where, "Medication", "more than one ACEi/ARB/ARNI")
    if sum(n in BB for n in names) > 1:
        F.add("ERROR", pid, where, "Medication", "two beta-blockers")
    if len(set(names)) != len(names):
        F.add("ERROR", pid, where, "Medication", "same drug listed twice")
    if "linagliptin" in names and "semaglutide" in names:
        F.add("ERROR", pid, where, "Medication", "DPP-4 inhibitor with a GLP-1 RA")
    if "spironolactone" in names and "potassium" in names:
        F.add("ERROR", pid, where, "Medication", "spironolactone with potassium chloride")
    if "apixaban" in names and "aspirin" in names and not any(c in p["Comorbidities"] for c in ASCVD):
        F.add("ERROR", pid, where, "Medication", "aspirin with apixaban without ASCVD")
    if "apixaban" in names and "atrial fibrillation" not in p["Comorbidities"]:
        F.add("ERROR", pid, where, "Medication", "apixaban without atrial fibrillation")
    if "tiotropium" in names and "COPD" not in p["Comorbidities"]:
        F.add("ERROR", pid, where, "Medication", "tiotropium without COPD")
    if "allopurinol" in names and "gout" not in p["Comorbidities"]:
        F.add("ERROR", pid, where, "Medication", "allopurinol without gout")
    if gfr is not None:
        for m in meds:
            if g.drug(m) == "metformin" and g.metformin_for(gfr) != m:
                F.add("ERROR", pid, where, "Medication", f"{m} not allowed / wrong dose at eGFR {gfr}")
        if "empagliflozin" in names and gfr < 20:
            F.add("ERROR", pid, where, "Medication", f"empagliflozin with eGFR {gfr} < 20")
        if "spironolactone" in names and gfr < 30 and ctx == "discharge":
            F.add("ERROR", pid, where, "Medication", f"spironolactone at discharge with eGFR {gfr} < 30")
    if ctx == "discharge":
        if k is not None and "spironolactone" in names and k > 5.0:
            F.add("ERROR", pid, where, "Medication", f"spironolactone at discharge with K {k}")
        if hf_type and hf_type.startswith("HFrEF") and not set(names) & BB:
            F.add("ERROR", pid, where, "Medication", "HFrEF discharged without a beta-blocker")
        if "apixaban" in names and age is not None:
            right = g.apixaban_for(age, weight, cr)
            if right not in meds:
                F.add("ERROR", pid, where, "Medication", f"apixaban dose should be '{right}'")


def pull_dates(text: str) -> tuple[list[date], str]:
    found = []
    for pat, conv in DATE_PATS:
        def keep(m):
            try:
                found.append(conv(m))
            except (ValueError, KeyError):
                return m.group(0)
            return " "
        text = re.sub(pat, keep, text)
    return found, text


def normalize(text: str) -> str:
    t = text.lower()
    for brand, generic in BRANDS.items():
        t = re.sub(rf"\b{generic} \({brand}\)", generic, t)
        t = re.sub(rf"\b{brand}\b", generic, t)
    for a, b in ((r" po\b", ""), (r"\bqhs\b", "nightly"), (r"\bw/o\b", "without"), (r"\bw/(?=\s)", "with"),
                 (r"\bnkda\b", "no known drug allergies"), (r"\bneg\b", "negative")):
        t = re.sub(a, b, t)
    return re.sub(r"\s+", " ", t)


def negations(text: str) -> int:
    return len(re.findall(NEG, re.sub(r"net neg(ative)?", "", text.lower())))


def check_realistic(F, pts, notes, adm, path):
    """The realistic Note_Text against Note_Text_Clean, plus identifiers and annotations."""
    from collections import Counter
    try:
        roster = pd.read_excel(path, "Clinicians", keep_default_na=False)
        phi = pd.read_excel(path, "PHI_Annotations", keep_default_na=False)
    except ValueError:
        F.add("ERROR", "", "workbook", "Realistic", "Clinicians or PHI_Annotations sheet missing")
        return 0
    names = set(roster.Name)
    lasts = {n.split()[-1] for n in names}
    firsts_lasts = {(n.split()[0], n.split()[-1]) for n in names}
    spans = {k: list(zip(g_.Start, g_.End)) for k, g_ in phi.groupby("Note_ID")}
    by_mrn = {str(r.MRN): r.Patient_ID for _, r in pts.iterrows()}
    name_re = {}
    for _, r in pts.iterrows():
        last, first = [x.strip() for x in r.Name.split(",")]
        name_re[r.Patient_ID] = re.compile(rf"\b({re.escape(first)} {re.escape(last)}|{re.escape(last)}, {re.escape(first)}|"
                                           rf"{re.escape(last.upper())}, {re.escape(first.upper())})\b")
    pinfo = pts.set_index("Patient_ID")
    checked = 0
    for _, r in notes.iterrows():
        pid, styled, clean = r.Patient_ID, str(r.Styled), str(r.Note_Text)
        p = pinfo.loc[pid]
        where = f"{r.Encounter_ID} {r.Note_Type} {r.Encounter_Date} (realistic)"
        m = ID_LINE.match(clean)
        body = clean[m.end():] if m and "MRN" in m.group(0) else clean
        # --- clinical facts carried through ---
        cd, crest = pull_dates(body)
        sd, srest = pull_dates(styled)
        if set(cd) - set(sd):
            F.add("ERROR", pid, where, "Realistic", f"dates lost: {sorted(set(cd) - set(sd))[:3]}")
        nd0 = date.fromisoformat(str(r.Encounter_Date))
        allowed = set(cd) | {date.fromisoformat(p.DOB), nd0, nd0 + timedelta(days=1)} | {
            date.fromisoformat(str(x)) for x in (r.Admission_Date, r.Discharge_Date) if str(x)}
        extra = set(sd) - allowed
        if extra:
            F.add("ERROR", pid, where, "Realistic", f"date not in the clean note or the header: {sorted(extra)[:3]}")
        tm = r"\b\d{1,2}:\d{2}\b"
        cn = Counter(re.findall(r"\d+(?:\.\d+)?", re.sub(tm, " ", crest)))
        sn = Counter(re.findall(r"\d+(?:\.\d+)?", re.sub(tm, " ", srest)))
        lost = cn - sn
        if lost:
            F.add("ERROR", pid, where, "Realistic", f"numbers lost or changed: {dict(lost)}")
        ns_ = normalize(styled)
        for meds in meds_of(body):
            for mm in meds:
                if mm.lower() not in ns_:
                    F.add("ERROR", pid, where, "Realistic", f"medication '{mm}' not carried into the realistic text")
        for d in (KNOWN - {"potassium"}) | {"potassium chloride"}:  # "potassium" alone is the lab (K)
            if re.search(rf"\b{d}\b", body.lower()) and not re.search(rf"\b{d}\b", ns_):
                F.add("ERROR", pid, where, "Realistic", f"drug '{d}' missing from the realistic text")
        if negations(ns_) < negations(body):
            F.add("ERROR", pid, where, "Realistic", "a negation (no / denies / without ...) was lost")
        for side in ("left", "right"):
            if len(re.findall(rf"\b{side}\b", ns_)) < len(re.findall(rf"\b{side}\b", body.lower())):
                F.add("ERROR", pid, where, "Realistic", f"laterality '{side}' lost")
        # --- identifiers in the realistic text ---
        nd = date.fromisoformat(str(r.Encounter_Date))
        dob = date.fromisoformat(p.DOB)
        age = g.age_at(dob, nd)
        for pat in (r"\b(\d{2,3}) ?(?:yo|y/o)\b", r"\b(\d{2,3})[MF]\b", r"Age/Sex: (\d+) [MF]", r"\b(\d{2,3})-year-old"):
            for a in re.findall(pat, styled):
                if int(a) != age:
                    F.add("ERROR", pid, where, "Realistic", f"age {a} but {age} on the note date")
        for sx in re.findall(r"\b\d{2,3} ?(?:yo )?([MF])\b|Age/Sex: \d+ ([MF])", styled):
            if (sx[0] or sx[1]) != p.Sex:
                F.add("ERROR", pid, where, "Realistic", "sex in the header does not match")
        for mr in re.findall(r"\b(?:MRN|MR#|MR)\s*[:#]?\s*#?\s*(\d{6,10})", styled):
            if int(mr) != int(p.MRN):
                F.add("ERROR", pid, where, "Realistic", f"MRN {mr} is not this patient's")
        for dm in re.finditer(r"DOB:? ", styled):
            ds_, _ = pull_dates(styled[dm.end():dm.end() + 12])
            if not ds_ or ds_[0] != dob:
                F.add("ERROR", pid, where, "Realistic", "DOB does not match")
        enc = int(str(r.Encounter_ID).split("-")[1])
        for c in re.findall(r"CSN: (\d+)", styled):
            if int(c) - 1_000_000_000 != enc:
                F.add("ERROR", pid, where, "Realistic", "CSN does not match the encounter")
        for c in re.findall(r"FIN (\d+)", styled):
            if int(c) != enc:
                F.add("ERROR", pid, where, "Realistic", "FIN does not match the encounter")
        for label, want in (("Date of Service: ", nd), ("Admission Date: ", r.Admission_Date),
                            ("Discharge Date: ", r.Discharge_Date)):
            for dm in re.finditer(label, styled):
                got, _ = pull_dates(styled[dm.end():dm.end() + 12])
                if not got or got[0].isoformat() != str(want):
                    F.add("ERROR", pid, where, "Realistic", f"'{label.strip()}' does not match the structured date")
        head = styled.split("\n\n", 1)[0] if "\n\n" in styled else ""
        if not (re.search(r"MRN|MR#|CSN|FIN|Received:|Discharge date:", head) or any(re.fullmatch(p_, head.strip()) for p_, _ in DATE_PATS)):
            head = ""  # no header block: the note starts with its body
        head = re.sub(r"(DOB:? |Admission Date: |Discharge Date: )\S+(?: \d{1,2}, \d{4})?", " ", head)
        for d_ in pull_dates(head)[0]:
            if d_ != nd:
                F.add("ERROR", pid, where, "Realistic", f"header date {d_} is not the note date {nd}")
        for mr in re.findall(r"\b0*(\d{7})\b", styled):
            if mr in by_mrn and by_mrn[mr] != pid:
                F.add("ERROR", pid, where, "Realistic", f"another patient's MRN ({by_mrn[mr]})")
        for other, rx in name_re.items():
            if other != pid and rx.search(styled):
                F.add("ERROR", pid, where, "Realistic", f"another patient's name ({other})")
        for dr in re.findall(r"\bDr\. ([A-Z][^\s,;.]+)", styled):
            if dr not in lasts:
                F.add("ERROR", pid, where, "Identity", f"'Dr. {dr}' is not on the fictional clinician roster")
        for cm in re.finditer(r"(?:,| ) ?(?:MD|DO|NP|PA-C|RN)\b", styled):
            before = re.sub(r",? BSN$", "", styled[max(0, cm.start() - 45):cm.start()])
            if not any(before.endswith(n) or before.endswith(f"{l}, {f_}") or before.rstrip(",").endswith(f"{l}, {f_}")
                       for n, (f_, l) in zip([f"{a} {b}" for a, b in firsts_lasts], firsts_lasts)):
                F.add("ERROR", pid, where, "Identity", f"credential without a roster clinician: '...{before[-30:]}'")
        for ph in re.findall(r"\(?\b(\d{3})\)?[-. ](\d{3})[-. ](\d{4})\b", styled):
            if ph[1] != "555" or not ph[2].startswith("01"):
                F.add("ERROR", pid, where, "Identity", f"phone number outside the fictional 555-01xx range: {'-'.join(ph)}")
        if r.Author and r.Author.split(",")[0] not in names:
            F.add("ERROR", pid, where, "Identity", f"author '{r.Author}' is not on the roster")
        # --- PHI annotations: exact and complete ---
        sp = spans.get(r.Note_ID, [])
        rows = phi[phi.Note_ID == r.Note_ID] if len(sp) else phi.iloc[0:0]
        for _, a in rows.iterrows():
            if styled[int(a.Start):int(a.End)] != str(a.Text):
                F.add("ERROR", pid, where, "PHI", f"annotation {a.Start}-{a.End} does not match the text")
        last, first = [x.strip() for x in p.Name.split(",")]
        must = [rf"(?<![\w/]){re.escape(x)}(?![\w/])" for x in (last, last.upper(), first, first.upper())]
        must += [rf"\b0*{p.MRN}\b", r"\(?\b\d{3}\)?[-. ]555[-. ]01\d\d\b"] + [pat for pat, _ in DATE_PATS]
        must += [rf"\b{re.escape(n)}\b" for n in names]
        for pat in must:
            for mm in re.finditer(pat, styled):
                if not any(a <= mm.start() and mm.end() <= b for a, b in sp):
                    F.add("ERROR", pid, where, "PHI", f"identifier '{mm.group(0)}' is not annotated")
        checked += 1
    return checked


def num(pat, text, cast=float):
    m = re.search(pat, text)
    return cast(m.group(1)) if m else None


def main():
    path = Path(sys.argv[1]).resolve()
    pts = pd.read_excel(path, "Patients", keep_default_na=False)
    notes = pd.read_excel(path, "Encounters_Notes", keep_default_na=False)
    adm = pd.read_excel(path, "Admissions", keep_default_na=False)
    F = Findings()
    realistic = "Note_Text_Clean" in notes.columns
    notes["Styled"] = notes.Note_Text
    if realistic:  # clinical checks run on the canonical text; the realistic text is checked against it below
        notes["Note_Text"] = notes.Note_Text_Clean

    # ---------------- Identity ----------------
    all_text = "\n".join(notes.Styled)
    for label, pat in IDENTIFIERS.items():
        if realistic and label in ("clinician name", "phone number"):
            continue  # checked per note against the fictional roster and the 555-01xx range
        for m in sorted(set(re.findall(pat, all_text)))[:5]:
            F.add("ERROR", "", "notes", "Identity", f"possible real-world {label}: {m if isinstance(m, str) else m[0]}")
    if pts.MRN.duplicated().any():
        F.add("ERROR", "", "Patients", "Identity", "duplicate MRN")
    if pts.Name.duplicated().any():
        F.add("ERROR", "", "Patients", "Identity", "duplicate patient name")
    for _, p in pts.iterrows():
        if p.Name in FAMOUS:
            F.add("ERROR", p.Patient_ID, "Patients", "Identity", f"name matches a well-known person: {p.Name}")
        if not str(p.get("Synthetic_Record", "")).startswith("Yes"):
            F.add("ERROR", p.Patient_ID, "Patients", "Identity", "not flagged as a synthetic record")
        if not re.fullmatch(r"\d{7}", str(p.MRN)):
            F.add("WARN", p.Patient_ID, "Patients", "Identity", "MRN not 7 digits")

    for _, p in pts.iterrows():
        pid, sex, dob = p.Patient_ID, p.Sex, date.fromisoformat(p.DOB)
        pn = notes[notes.Patient_ID == pid].copy()
        pn["d"] = pd.to_datetime(pn.Encounter_Date).dt.date
        pa = adm[adm.Patient_ID == pid].sort_values("Admission_Number")
        stays = [(date.fromisoformat(str(r.Admit_Date)), date.fromisoformat(str(r.Discharge_Date)), r) for _, r in pa.iterrows()]
        index_dc = stays[0][1]
        first_re = stays[1][0] if len(stays) > 1 else None

        # ---------------- Patient-level ----------------
        if g.age_at(dob, date.fromisoformat(p.Admit_Date)) != p.Age:
            F.add("ERROR", pid, "Patients", "Patient", "Age does not match DOB at admission")
        h = p.Height_cm / 100
        if abs(p.Weight_kg / h**2 - p.BMI) > 0.3:
            F.add("ERROR", pid, "Patients", "Patient", "BMI does not match height and weight")
        if not (17 <= p.BMI <= 50 and 140 <= p.Height_cm <= 200):
            F.add("WARN", pid, "Patients", "Patient", f"unusual BMI {p.BMI} / height {p.Height_cm}")
        wrong = "Ms." if sex == "M" else "Mr."
        last = p.Name.split(",")[0].strip()
        for _, r in pn.iterrows():
            t, where = r.Note_Text, f"{r.Encounter_ID} {r.Note_Type} {r.Encounter_Date}"
            if f"{wrong} {last}" in t:
                F.add("ERROR", pid, where, "Patient", "courtesy title does not match sex")
            for a in re.findall(r"\b(\d{2,3})-year-old\b", t):
                if int(a) != g.age_at(dob, r.d):
                    F.add("ERROR", pid, where, "Patient", f"age {a} in note but {g.age_at(dob, r.d)} on that date")
            # Vitals
            for hr in map(int, re.findall(r"heart rate (?:is |of )?(\d+)", t, re.I)):
                if not 40 <= hr <= 160:
                    F.add("ERROR", pid, where, "Vitals", f"heart rate {hr}")
            for s_, d_ in re.findall(r"[Bb]lood pressure (?:is |of |today was )?(\d+)/(\d+)", t):
                s_, d_ = int(s_), int(d_)
                if not (80 <= s_ <= 210 and 40 <= d_ <= 120 and d_ < s_ - 15):
                    F.add("ERROR", pid, where, "Vitals", f"blood pressure {s_}/{d_}")
            for rr in map(int, re.findall(r"respiratory rate (\d+)", t)):
                if not 10 <= rr <= 36:
                    F.add("ERROR", pid, where, "Vitals", f"respiratory rate {rr}")
            for o2 in map(int, re.findall(r"[Ss]aturating (\d+)%", t)):
                if not 85 <= o2 <= 100:
                    F.add("ERROR", pid, where, "Vitals", f"SpO2 {o2}%")
            for tf in map(float, re.findall(r"temperature of (\d+\.\d)", t)):
                if not 95.0 <= tf <= 104.0:
                    F.add("ERROR", pid, where, "Vitals", f"temperature {tf}")
            for wt in map(float, re.findall(r"[Ww]eight (?:is |of |was |this morning )?(\d+(?:\.\d)?) kg", t)):
                if not 0.8 * p.Weight_kg <= wt <= 1.15 * p.Weight_kg:
                    F.add("WARN", pid, where, "Vitals", f"weight {wt} kg far from admission weight {p.Weight_kg} kg")
            # Labs
            for k in map(float, re.findall(r"[Pp]otassium (?:of |was |is )?(\d\.\d)", t)):
                if not 2.8 <= k <= 6.8:
                    F.add("ERROR", pid, where, "Labs", f"potassium {k}")
            for na in map(int, re.findall(r"[Ss]odium (\d{3})\b", t)):
                if not 125 <= na <= 150:
                    F.add("ERROR", pid, where, "Labs", f"sodium {na}")
            for gl in map(int, re.findall(r"[Gg]lucose (?:of )?(\d{2,3})\b", t)):
                if not 35 <= gl <= 700:
                    F.add("ERROR", pid, where, "Labs", f"glucose {gl}")
            for hb in map(float, re.findall(r"[Hh]emoglobin (\d+\.\d)", t)):
                if not 6.0 <= hb <= 18.5:
                    F.add("ERROR", pid, where, "Labs", f"hemoglobin {hb}")
            pairs = (re.findall(r"creatinine (\d+\.\d) \(eGFR (\d+)", t)
                     + re.findall(r"[Bb]aseline creatinine is (\d+\.\d) \(eGFR (\d+)", t)
                     + re.findall(r"Creatinine is (\d+\.\d) \(eGFR (\d+)", t)
                     + re.findall(r"\(baseline (\d+\.\d), eGFR (\d+)\)", t))
            for k in map(float, re.findall(r"\bK (\d\.\d)", t)):
                if not 2.8 <= k <= 6.8:
                    F.add("ERROR", pid, where, "Labs", f"potassium {k}")
            for cr, gfr in pairs:
                exp = g.egfr(float(cr), g.age_at(dob, r.d), sex)
                if abs(exp - int(gfr)) > 1:
                    F.add("ERROR", pid, where, "Labs", f"eGFR {gfr} for creatinine {cr} (CKD-EPI 2021 gives {exp})")

            # Medication lists anywhere in the note
            gfr_here = num(r"\(eGFR (\d+)\)", t, int)
            for meds in meds_of(t):
                check_med_list(F, pid, where, meds, p, gfr=gfr_here)

        # NSAID documented as a cause of admission must be stopped at that discharge
        for _, r in pn[pn.Note_Type == "ED Note"].iterrows():
            if NSAID.search(r.Note_Text) or "ibuprofen" in r.Note_Text:
                ds = pn[(pn.Note_Type == "Discharge Summary") & (pn.d >= r.d)].sort_values("d")
                if ds.empty or not re.search(r"NSAIDs? (discontinued|stopped)|STOPPED: ibuprofen|avoid all NSAIDs", ds.Note_Text.iloc[0]):
                    F.add("ERROR", pid, f"{r.Encounter_ID} ED Note", "Medication", "NSAID use documented but not stopped at discharge")

        # Every free-standing eGFR in the index discharge summary must be the discharge or the baseline value
        ds0 = pn[(pn.Note_Type == "Discharge Summary")].sort_values("d")
        if len(ds0):
            t0 = ds0.Note_Text.iloc[0]
            paired = {m.end() for m in re.finditer(r"(creatinine|Creatinine is|creatinine is) \d+\.\d \(eGFR \d+", t0)}
            for m in re.finditer(r"eGFR (\d+)", t0):
                if m.end() in paired:
                    continue
                if int(m.group(1)) not in (int(p.Discharge_eGFR), int(p.eGFR_baseline)):
                    F.add("ERROR", pid, f"{ds0.Encounter_ID.iloc[0]} Discharge Summary", "Labs",
                          f"eGFR {m.group(1)} is neither the discharge ({p.Discharge_eGFR}) nor the baseline ({p.eGFR_baseline}) value")

        # Interpreter and family
        hps = pn[pn.Note_Type == "H&P Note"]
        for _, r in hps.iterrows():
            said = "interpreter" in r.Note_Text
            if p.Interpreter_Needed == "Yes" and not said:
                F.add("ERROR", pid, f"{r.Encounter_ID} H&P", "Patient", "non-English speaker without interpreter documented")
            if p.Interpreter_Needed == "No" and said:
                F.add("ERROR", pid, f"{r.Encounter_ID} H&P", "Patient", "interpreter documented for an English speaker")
        txt = " ".join(pn.Note_Text).lower()
        spouse_words = re.findall(r"\b(wife|husband)\b", txt)
        if p.Marital_Status != "MARRIED" and spouse_words:
            F.add("ERROR", pid, "notes", "Patient", f"'{spouse_words[0]}' mentioned but marital status is {p.Marital_Status}")
        if p.Marital_Status == "MARRIED" and ("husband" if sex == "M" else "wife") in spouse_words:
            F.add("ERROR", pid, "notes", "Patient", "spouse term does not match the patient's sex")

        # ---------------- Stays ----------------
        prev_dc, prev_meds = None, None
        for admit, dc, r in stays:
            where = f"admission {r.Admission_Number} ({r.Admit_Date})"
            if (dc - admit).days != int(r.LOS_days) or int(r.LOS_days) < 1:
                F.add("ERROR", pid, where, "Stay", "LOS does not match dates")
            if prev_dc and admit <= prev_dc:
                F.add("ERROR", pid, where, "Stay", "overlaps the previous stay")
            if r.Admission_Kind == "Readmission" and (dc - index_dc).days > 365:
                F.add("ERROR", pid, where, "Stay", "readmission ends more than 365 days after the index discharge")
            age = g.age_at(dob, dc)
            meds = str(r.Discharge_Meds).split("; ")
            check_med_list(F, pid, where + " discharge list", meds, p, gfr=int(r.Discharge_eGFR), ctx="discharge",
                           hf_type=p.HF_Type, age=age, weight=float(r.Discharge_Weight_kg), cr=float(r.Discharge_Creatinine),
                           k=p.Discharge_Potassium if r.Admission_Kind == "Index" else None)
            if g.egfr(float(r.Discharge_Creatinine), age, sex) != int(r.Discharge_eGFR):
                F.add("ERROR", pid, where, "Labs", "discharge eGFR does not match discharge creatinine")
            stay_notes = pn[(pn.d >= admit) & (pn.d <= dc) & (pn.Encounter_Type == "Inpatient")]
            ds = stay_notes[stay_notes.Note_Type == "Discharge Summary"]
            if len(ds) != 1:
                F.add("ERROR", pid, where, "Stay", f"{len(ds)} discharge summaries")
            elif "; ".join(meds) not in ds.Note_Text.iloc[0]:
                F.add("ERROR", pid, where, "Medication", "discharge summary list differs from the structured discharge list")
            if r.Admission_Kind == "Readmission":
                home = str(r.Home_Meds_at_Admit).split("; ")
                hp = stay_notes[stay_notes.Note_Type == "H&P Note"]
                if len(hp) != 1 or "; ".join(home) not in hp.Note_Text.iloc[0]:
                    F.add("ERROR", pid, where, "Medication", "H&P home list differs from the structured admission list")
                # Carry-over: every drug at admission must come from the previous discharge or a documented follow-up
                fu_text = " ".join(pn[(pn.Encounter_Type != "Inpatient") & (pn.d > stays[0][1]) & (pn.d < admit)].Note_Text)
                for m in home:
                    base = m.split(" ")[0]
                    if m not in prev_meds and base not in fu_text and g.drug(m) not in {g.drug(x) for x in prev_meds}:
                        F.add("ERROR", pid, where, "Medication", f"'{m}' at admission has no source (not on the prior "
                                                                  f"discharge list or started at follow-up)")
                for m in prev_meds:
                    switched = f"switch {m} to" in fu_text
                    if g.drug(m) not in {g.drug(x) for x in home} and "x7 days" not in m and not switched \
                            and "Stop " + g.drug(m) not in fu_text:
                        F.add("ERROR", pid, where, "Medication", f"'{m}' from the prior discharge vanished without a reason")
                # Reason coherence
                ed = stay_notes[stay_notes.Note_Type == "ED Note"].Note_Text.iloc[0]
                hr, k_, gl, hb = (num(r"heart rate (\d+)", ed, int), num(r"potassium (\d\.\d)", ed),
                                  num(r"glucose (\d+)", ed, int), num(r"hemoglobin (\d+\.\d)", ed))
                cr_a = float(r.Admit_Creatinine)
                rules = {
                    "AF RVR": (hr is not None and hr >= 110 and "atrial fibrillation" in p.Comorbidities, "AF with RVR needs AF and HR >= 110"),
                    "Hyperkalemia": (k_ is not None and k_ >= 5.8 and any(g.has(home, *x) for x in (["spironolactone"], list(RAAS))),
                                     "hyperkalemia needs K >= 5.8 on a potassium-raising drug"),
                    "Hypoglycemia": (gl is not None and gl < 70 and any("glargine" in x for x in home), "hypoglycemia needs glucose < 70 on insulin"),
                    "Hyperglycemia": (gl is not None and gl >= 300, "hyperglycemia needs glucose >= 300"),
                    "GI bleed": (hb is not None and hb < 8.5, "GI bleed needs a hemoglobin drop"),
                    "AKI": (cr_a >= 1.5 * float(prev_cr) - 0.05, "AKI needs creatinine >= 1.5x baseline"),
                    "Heart failure": (float(r.Admit_Weight_kg) - float(prev_w) >= 1.5, "HF readmission needs weight gain"),
                    "COPD": ("COPD" in p.Comorbidities, "COPD exacerbation needs COPD"),
                    "Chest pain": ("CAD" in p.Comorbidities, "chest pain admission assigned to a patient with CAD"),
                }
                ok, why = rules.get(r.Reason_Group, (True, ""))
                if not ok:
                    F.add("ERROR", pid, where, "Readmission", why)
                if r.Reason_Group not in ("Heart failure", "Pneumonia", "COPD") and "NC" in ed.split("saturating")[-1][:20]:
                    F.add("WARN", pid, where, "Vitals", "supplemental oxygen for a non-respiratory readmission")
            prev_dc, prev_meds = dc, meds
            prev_cr, prev_w = r.Discharge_Creatinine, r.Discharge_Weight_kg

        # ---------------- Follow-up timing ----------------
        post = pn[(pn.Encounter_Type != "Inpatient") & (pn.d > index_dc)]
        for _, r in post.iterrows():
            days = (r.d - index_dc).days
            key = ("hf_call" if "days after discharge" in r.Note_Text and r.Note_Type == "Telephone Encounter"
                   else "lab_call" if "BMP drawn after discharge" in r.Note_Text
                   else "pcp_fu" if r.Note_Type == "Outpatient PCP Visit" else r.Note_Type)
            lo_hi = FOLLOWUP_WINDOWS.get(key)
            where = f"{r.Encounter_ID} {r.Note_Type} {r.Encounter_Date}"
            if lo_hi and not lo_hi[0] <= days <= lo_hi[1]:
                F.add("ERROR", pid, where, "Follow-up", f"{key} on day {days}, expected day {lo_hi[0]}-{lo_hi[1]}")
            if first_re and r.d >= first_re:
                F.add("ERROR", pid, where, "Follow-up", "index follow-up dated after the first readmission")
            if any(a <= r.d <= d for a, d, _ in stays):
                F.add("ERROR", pid, where, "Follow-up", "outpatient contact dated inside a hospital stay")
            m = re.search(r"returns (\d+) days after discharge", r.Note_Text)
            if m and int(m.group(1)) != days:
                F.add("ERROR", pid, where, "Follow-up", "stated days since discharge differs from dates")
            m = re.search(r"Called .*? (\d+) days after discharge", r.Note_Text)
            if m and int(m.group(1)) != days:
                F.add("ERROR", pid, where, "Follow-up", "stated days since discharge differs from dates")
        # Index stay must have a pre-admission outpatient visit within 12 months
        pre = pn[(pn.Encounter_Type == "Outpatient") & (pn.d < stays[0][0])]
        if pre.empty or (stays[0][0] - pre.d.max()).days > 365:
            F.add("ERROR", pid, "index", "Follow-up", "no outpatient visit within 12 months before the index stay")

    n_real = check_realistic(F, pts, notes, adm, path) if realistic else 0

    out = pd.DataFrame(F.rows, columns=["Severity", "Patient_ID", "Where", "Area", "Finding"])
    summary = (out.groupby(["Area", "Severity"]).size().unstack(fill_value=0) if len(out)
               else pd.DataFrame({"Result": ["No findings"]}))
    report = path.with_name(f"clinical_verification_{path.stem}.xlsx")
    with pd.ExcelWriter(report, engine="openpyxl") as xw:
        summary.to_excel(xw, sheet_name="Summary")
        out.to_excel(xw, sheet_name="Findings", index=False)
    n_lists = sum(len(meds_of(t)) for t in notes.Note_Text)
    print(f"Checked {len(pts)} patients, {len(adm)} hospital stays, {len(notes)} notes, {n_lists} medication lists in notes")
    if realistic:
        print(f"Realistic text: {n_real} notes compared with their clean version; PHI annotations checked")
    print(f"ERROR {sum(out.Severity == 'ERROR')}  WARN {sum(out.Severity == 'WARN')}  -> {report.name}")
    if len(out):
        print(out.head(40).to_string(index=False))


if __name__ == "__main__":
    main()
