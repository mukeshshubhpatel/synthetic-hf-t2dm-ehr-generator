"""Realistic, unstructured EHR text from the engine's clean notes.

The clinical engine writes every note as tidy prose with one of a few header lines. Real notes
look different: each note type has its own EHR header, the same fact is written many ways
("56-year-old man", "56 yo M", "56M"), clinicians use shorthand and brand names, some write in
sections and some in prose, dates come in several formats, and notes end with a signature,
sometimes a resident attestation, and now and then a typo.

This module rewrites each clean note in that style. It never changes a clinical fact: numbers,
dates, drugs, doses and negations are carried through (verify_all_clinical.py checks this note by
note against the clean text, which the generator keeps in Note_Text_Clean).

Everything is fictional:
  * clinicians come from a generated roster (Clinicians sheet); their surnames never match a
    patient's, and famous names are blocked
  * phone numbers use the 555-0100 to 555-0199 range, which is reserved for fiction
  * no hospital or clinic names; locations are generic units and rooms ("5 East, Rm 512B")
  * the study ID (MS-0001) does not appear in the realistic text, as in real charts

It also records where every identifier sits in each note (PHI_Annotations sheet), so the data
can be used to train or test de-identification.

It uses its own random stream, so styling never changes the clinical cohort.
"""
from __future__ import annotations

import random
import re
from datetime import date, datetime, time, timedelta

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
ID_LINE = re.compile(r"^.{0,200}?ENC-\d+\)?\.?[ \t]*(?:--|:)?\s*", re.S)
AREA_CODES = ["617", "781", "508", "978", "857", "339"]

# Extra surname / first-name pools so the clinician roster is diverse and distinct from patients.
CLINICIAN_POOLS = [
    (["Iyer", "Reddy", "Mehta", "Rao", "Desai", "Kapoor", "Menon", "Bose"],
     ["Anil", "Priya", "Rahul", "Neha", "Sanjay", "Kavita", "Vikram", "Anjali"]),
    (["Park", "Choi", "Han", "Yoon", "Kang", "Seo"], ["Ji-won", "Min-jun", "Soo-jin", "Hyun", "Eun-ji", "Daniel"]),
    (["Okafor", "Adeyemi", "Mensah", "Owusu", "Eze", "Balogun"], ["Chidi", "Ngozi", "Kwame", "Ama", "Tunde", "Ifeoma"]),
    (["Haddad", "Khoury", "Nasser", "Saleh", "Aziz", "Karam"], ["Omar", "Layla", "Karim", "Rana", "Sami", "Nadia"]),
    (["Lindqvist", "Brennan", "Gallagher", "Novak", "Ferreira", "Castillo", "Moreau", "Becker", "Weiss", "Sato"],
     ["Claire", "Andrew", "Megan", "Paul", "Rebecca", "Thomas", "Laura", "Kevin", "Hannah", "Eric", "Julia", "Sean"]),
]
ROLES = [  # role, service label, credentials, (minimum, patients per clinician)
    ("ED", "Emergency Medicine", ["MD", "MD", "DO"], (3, 8)),
    ("HOSP", "Hospital Medicine", ["MD", "MD", "DO"], (4, 6)),
    ("RES", "Internal Medicine", ["MD"], (3, 8)),
    ("APP", "Hospital Medicine", ["NP", "PA-C"], (2, 20)),
    ("RN", "Nursing", ["RN", "RN", "BSN, RN"], (6, 4)),
    ("CARD", "Cardiology", ["MD"], (2, 12)),
    ("FELLOW", "Cardiology", ["MD"], (2, 25)),
    ("HFRN", "Heart Failure Clinic", ["RN", "BSN, RN"], (2, 25)),
    ("PCP", "Primary Care", ["MD", "MD", "DO", "NP"], (4, 5)),
    ("ENDO", "Endocrinology", ["MD", "MD", "NP"], (2, 15)),
]
SERVICE_ROLE = {"Emergency Medicine": "ED", "Hospital Medicine": "TEAM", "Nursing": "RN", "Cardiology": "CARD",
                "Cardiology (Echo Lab)": "ECHO", "HF Clinic RN": "HFRN", "Primary Care": "PCP",
                "Endocrinology": "ENDO", "Health Information Management": "HIM"}

BRAND = {"furosemide": "Lasix", "apixaban": "Eliquis", "empagliflozin": "Jardiance",
         "sacubitril-valsartan": "Entresto", "metoprolol succinate": "Toprol XL", "carvedilol": "Coreg",
         "atorvastatin": "Lipitor", "spironolactone": "Aldactone", "linagliptin": "Tradjenta",
         "semaglutide": "Ozempic", "insulin glargine": "Lantus", "tiotropium": "Spiriva",
         "pantoprazole": "Protonix", "potassium chloride": "KCl", "aspirin": "ASA"}

# Shorthand: (pattern, choices). A rule is switched on per note with the author's terseness.
SHORTHAND = [
    (r"\bacute decompensated heart failure\b", ["ADHF", "acute decompensated HF"]),
    (r"\bacute on chronic heart failure\b", ["acute on chronic HF", "AoC HF"]),
    (r"\bguideline-directed (?:medical )?therapy\b", ["GDMT"]),
    (r"\bheart failure\b", ["HF", "CHF"]),
    (r"\bshortness of breath\b", ["SOB", "dyspnea"]),
    (r"\bshort of breath\b", ["SOB"]),
    (r"\bexertional dyspnea\b", ["DOE", "dyspnea on exertion"]),
    (r"\bparoxysmal nocturnal dyspnea\b", ["PND"]),
    (r"\bchest pain\b", ["CP"]),
    (r"\btype 2 diabetes\b", ["T2DM", "DM2", "type 2 DM"]),
    (r"\bdiabetes\b", ["DM"]),
    (r"\bhypertension\b", ["HTN"]),
    (r"\batrial fibrillation\b", ["AF", "afib", "AFib", "a-fib"]),
    (r"\bblood pressure\b", ["BP"]),
    (r"\bheart rate\b", ["HR"]),
    (r"\brespiratory rate\b", ["RR"]),
    (r"\bsaturating\b", ["SpO2", "sat", "O2 sat"]),
    (r"\btemperature (?:of |was )?(?=\d)", ["T ", "temp "]),
    (r"\bpotassium (?:of |was |is )?(?=\d)", ["K "]),
    (r"\bsodium (?=\d)", ["Na "]),
    (r"\bmagnesium (?=\d)", ["Mg "]),
    (r"\bcreatinine(?! ratio)\b", ["Cr", "creat"]),
    (r"\bhemoglobin (?=\d)", ["Hgb ", "Hb "]),
    (r"\bplatelets (?=\d)", ["plt "]),
    (r"\bglucose (?=\d)", ["BG ", "glu "]),
    (r"\bchest x-ray\b", ["CXR"]),
    (r"\btransthoracic echocardiogram\b", ["TTE"]),
    (r"\bintake and output\b", ["I/O", "I&O", "I/Os"]),
    (r"\bnet negative\b", ["net neg", "net -"]),
    (r"\bNo known drug allergies\.", ["NKDA."]),
    (r"\bnegative\b", ["neg"]),
    (r"\bbilateral\b", ["b/l", "bilat"]),
    (r"\bwithout\b", ["w/o"]),
    (r"\bwith\b", ["w/"]),
    (r"\bhistory of\b", ["h/o", "hx of"]),
    (r"\bfollow[- ]up\b", ["f/u"]),
    (r"\bcontinue\b", ["cont", "c/w"]),
    (r"\bdischarge\b(?! summary)", ["d/c", "DC"]),
    (r"\bpatient\b", ["pt"]),
    (r"\b(?:approximately|about) (?=\d)", ["~"]),
    (r"\bweight\b", ["wt"]),
    (r"\bincreased\b", ["incr", "↑"]),
    (r"\bdecreased\b", ["decr", "↓"]),
    (r"\bmonths\b", ["mo"]),
    (r"\bweeks\b", ["wks"]),
    (r"\bhours\b", ["hrs", "h"]),
    (r"\bdue to\b", ["2/2"]),
    (r"\bconsistent with\b", ["c/w"]),
    (r"\bnausea and vomiting\b", ["N/V"]),
    (r"\bnon-tender\b", ["NT"]),
    (r"\bsinus rhythm\b", ["SR", "sinus"]),
    (r"\bas needed\b", ["PRN"]),
    (r"\bhospital medicine\b", ["hospitalist service", "medicine"]),
    (r"\bstatus post\b", ["s/p"]),
]
TYPOS = {"patient": "pateint", "received": "recieved", "breathing": "breathign", "swelling": "sweling",
         "improved": "imporved", "tolerated": "toleratd", "the": "teh", "and": "adn", "which": "whcih",
         "because": "becuase", "appointment": "appointmnet", "stable": "stabel", "morning": "mornign",
         "walking": "walkign", "family": "familiy", "reviewed": "reveiwed", "discussed": "dicussed",
         "overnight": "overnigth", "comfortable": "comfortalbe", "bathroom": "bathrom", "arranged": "arragned",
         "about": "abotu", "there": "their", "breath": "breathe", "pillows": "pilows", "weight": "wieght"}

LABELS = {
    "HPI": ("HISTORY OF PRESENT ILLNESS", "HPI", "History of present illness"),
    "PMH": ("PAST MEDICAL HISTORY", "PMH", "Past medical history"),
    "Home Meds": ("HOME MEDICATIONS", "Home meds", "Outpatient medications"),
    "Meds": ("MEDICATIONS", "Meds", "Current medications"),
    "Allergies": ("ALLERGIES", "All", "Allergies"),
    "Social": ("SOCIAL HISTORY", "SHx", "Social history"),
    "Family": ("FAMILY HISTORY", "FHx", "Family history"),
    "Functional": ("FUNCTIONAL STATUS", "Fxn", "Functional status"),
    "ROS": ("REVIEW OF SYSTEMS", "ROS", "Review of systems"),
    "Vitals": ("VITAL SIGNS", "VS", "Vitals"),
    "Exam": ("PHYSICAL EXAM", "PE", "Exam"),
    "Labs": ("LABS", "Labs", "Labs/data"),
    "ECG": ("ECG", "EKG", "ECG"),
    "Imaging": ("IMAGING", "Imaging", "Imaging"),
    "Echo": ("ECHO", "TTE", "Echo"),
    "Assessment": ("ASSESSMENT", "Assessment", "Impression"),
    "Plan": ("PLAN", "Plan", "Plan"),
    "A/P": ("ASSESSMENT AND PLAN", "A/P", "Assessment/Plan"),
    "ED Course": ("ED COURSE", "ED course", "MDM/ED course"),
    "Dispo": ("DISPOSITION", "Dispo", "Disposition"),
    "S": ("SUBJECTIVE", "S", "Subjective"),
    "O": ("OBJECTIVE", "O", "Objective"),
    "Course": ("HOSPITAL COURSE", "Hospital course", "Brief hospital course"),
    "Principal": ("PRINCIPAL DIAGNOSIS", "Principal dx", "Principal diagnosis"),
    "Dx": ("DISCHARGE DIAGNOSES", "DC dx", "Discharge diagnoses"),
    "Condition": ("CONDITION AT DISCHARGE", "Condition", "Condition at discharge"),
    "DC Data": ("DISCHARGE VITALS/LABS", "DC data", "Discharge data"),
    "Changes": ("MEDICATION CHANGES", "Med changes", "Medication changes"),
    "DC Meds": ("DISCHARGE MEDICATIONS", "DC meds", "Discharge medications"),
    "Instructions": ("PATIENT INSTRUCTIONS", "Instructions", "Instructions"),
    "Follow-up": ("FOLLOW-UP", "F/u", "Follow-up"),
    "Time": ("TIME", "Time", "Time"),
    "Reason": ("REASON FOR CONSULTATION", "Reason for consult", "Reason for consult"),
    "Recs": ("RECOMMENDATIONS", "Recs", "Recommendations"),
    "Indication": ("INDICATION", "Indication", "Indication/quality"),
    "Findings": ("FINDINGS", "Findings", "Findings"),
    "Comparison": ("COMPARISON", "Comparison", "Comparison"),
    "Complications": ("COMPLICATIONS", "Complications", "Complications"),
    "D": ("DATA", "D", "Data"), "Act": ("ACTION", "A", "Action"), "R": ("RESPONSE", "R", "Response"),
}
LIST_SECTIONS = {"Home Meds", "Meds", "DC Meds"}

# Sentence -> section rules per note family (first match wins; no match keeps the previous section).
RULES = {
    "ED": [(r"^History was obtained with", "HPI"), (r"^(On arrival|Vitals:)", "Vitals"),
           (r"^(JVP|He is afebrile|She is afebrile|On exam)", "Exam"), (r"^ECG", "ECG"),
           (r"^(Labs|Work-up)", "Labs"), (r"^(Chest x-ray|Bedside ultrasound)", "Imaging"),
           (r"^((He|She) was given|(He|She) voided|The medication list was)", "ED Course"),
           (r"^(Admitted|Hospital medicine will admit|Plan is admission)", "Dispo")],
    "HP": [(r"^History was obtained with", "HPI"), (r"history includes", "PMH"),
           (r"(medications at home|[Hh]e takes|[Ss]he takes)", "Home Meds"), (r"(allerg|NKDA)", "Allergies"),
           (r"(Review of systems|review of systems)", "ROS"),
           (r"(smok|drink|alcohol|\bdrugs\b|lives |married|widowed|divorced|retired|working|disabilit|"
            r"Insurance|health care proxy|works )", "Social"),
           (r"(mother|father|parents|brother|sister|[Ff]amily history)", "Family"),
           (r"(cane|walker|falls|independent)", "Functional"),
           (r"^(On examination|On exam)", "Exam"), (r"^(Admission labs|Labs)", "Labs"), (r"^ECG", "ECG"),
           (r"^Chest x-ray", "Imaging"), (r"most recent echo", "Echo"),
           (r"^(This is acute|Assessment:)", "A/P"), (r"^Plan:", "Plan")],
    "PROG": [(r"^(Hospital day|Brief update|Seen and examined|(He|She) (feels|says|reports|slept|had no|had a bowel|"
              r"notes|is tolerating)|(His|Her) (husband|wife|sister|son|daughter) was|Mr\. \S+ had|Ms\. \S+ had)", "S"),
             (r"^(We will|Continue|Still volume|IV furosemide was|Likely discharge|(He|She) is not yet|Glucose is at goal|"
              r"Basal-correction|Potassium chloride|Magnesium sulfate|The creatinine rise|Daily BMP|Acute decompensated|"
              r"PT |Heart failure teaching|Social work|Iron studies)", "A/P"),
             (r"^(Weight|Intake and output|(He|She) was net|Vitals:|(He|She) is afebrile|On exam|Exam shows|JVP|Labs|"
              r"This morning|Telemetry|Sugars|(His|Her) (standing )?weight|Fingersticks)", "O")],
    "DS": [(r"^Principal diagnosis:", "Principal"), (r"^Hospital course:", "Course"),
           (r"^Diagnoses at discharge", "Dx"), (r"^(He|She) left stable", "Condition"),
           (r"^Discharge weight", "DC Data"),
           (r"^(We changed|We stopped|We started|MRA |SGLT2 inhibitor|NSAIDs discontinued|Medication changes:|"
            r"No medication changes)", "Changes"),
           (r"[Dd]ischarge medications are", "DC Meds"),
           (r"^((He|She) should follow|Empagliflozin should|Hypoglycemia recognition|Teach-back|Medication reconciliation|"
            r"Pharmacy refill)", "Instructions"),
           (r"^(The heart failure nurse|With an LVEF|No results are pending|Cardiology will|(He|She) should see)",
            "Follow-up"),
           (r"^((He|She) is discharged|Home health|PT cleared)", "Dispo"), (r"^More than \d+ minutes", "Time")],
    "CLINIC": [(r"(takes |current medications are|reconciled medications)", "Meds"),
               (r"^(Blood pressure|BP |JVP|Labs today|BMP shows|Echo today|HbA1c|Creatinine is|Sensation|PHQ|"
                r"(He|She) walked)", "O"),
               (r"^(Heart failure is|Diabetes is|Annual retinal|Return|We |Influenza|I asked|Referred|Today we will|"
                r"No titration|Repeat|Cardiac rehab|Chronic HF|Continue|(He|She) is euvolemic|The SGLT2|The statin|"
                r"Dietitian|Stop |An SGLT2|Diabetes education|HbA1c is (at|above) goal)", "A/P")],
    "CONSULT": [(r"^((He|She) is responding|Fingersticks)", "Assessment"),
                (r"^(We |At discharge|For guideline|With an EF|SGLT2|MRA)", "Recs")],
    "ECHO": [(r"performed", "Indication"), (r"^(It shows|The IVC|There is no)", "Findings"),
             (r"^Compared", "Comparison"), (r"tolerated", "Complications")],
    "RN": [(r"(insulin given|Potassium chloride|Magnesium sulfate|Reinforced|Ambulated|Oriented to the room|"
            r"Discharge teaching|Peripheral IV removed|Report called|fall precautions)", "Act"),
           (r"^(No falls|Left the unit)", "R")],
}
FAMILY = {"ED Note": "ED", "H&P Note": "HP", "Progress Note": "PROG", "Discharge Summary": "DS",
          "Outpatient PCP Visit": "CLINIC", "Cardiology Follow-up": "CLINIC", "Cardiology Clinic Visit": "CLINIC",
          "Endocrinology Visit": "CLINIC", "Assessment & Plan Note": "CONSULT", "Procedure Note": "ECHO",
          "Nursing Note": "RN"}
CANON = {"DS": ["Principal", "Course", "Dx", "Condition", "DC Data", "Changes", "DC Meds", "Instructions",
                "Follow-up", "Dispo", "Time"],
         "PROG": ["S", "O", "A/P"], "CLINIC": ["S", "Meds", "O", "A/P"], "CONSULT": ["Reason", "Assessment", "Recs"],
         "ECHO": ["Indication", "Findings", "Comparison", "Complications"]}
FIRST_SECTION = {"ED": "HPI", "HP": "HPI", "PROG": "S", "DS": "Course", "CLINIC": "S", "CONSULT": "Reason",
                 "ECHO": "Indication", "RN": "D"}
PROBLEMS = [  # inside an H&P assessment and plan: sentence -> problem
    (r"(full code|DNR|code status)", "Code status"), (r"VTE prophylaxis", "PPx"),
    (r"(PT and OT|Expect a stay|Anticipate discharge)", "Dispo"),
    (r"(Atrial fibrillation|CHA2DS2|rate control)", "AFib"), (r"(Troponin|ACS|angina)", "CAD / troponin"),
    (r"(COPD|bronchodilat)", "COPD"), (r"(OSA|CPAP)", "OSA"), (r"([Aa]nemia|ferritin|iron)", "Anemia"),
    (r"(gout|allopurinol)", "Gout"), (r"(diabetes|HbA1c|insulin|hypoglyc)", "T2DM"),
    (r"(baseline creatinine|CKD|renal function|nephrotox)", "CKD"), (r"(replete electrolytes|magnesium)", "FEN/lytes"),
    (r"^Blood pressure", "HTN"), (r"(obes|BMI)", "Obesity"),
]
TITLES = {
    "ED Note": ["ED Provider Note", "EMERGENCY DEPARTMENT NOTE", "ED Physician Documentation"],
    "H&P Note": ["History and Physical", "ADMISSION H&P", "Admission History & Physical"],
    "Progress Note": ["Progress Note", "Hospital Medicine Daily Progress Note", "PROGRESS NOTE - HD#{hd}"],
    "Discharge Summary": ["Discharge Summary", "DISCHARGE SUMMARY", "Hospital Discharge Summary"],
    "Assessment & Plan Note": ["{svc} Consult Note", "{SVC} CONSULT", "Inpatient {svc} Consultation"],
    "Procedure Note": ["Transthoracic Echocardiogram Report", "ECHO REPORT", "TTE - Limited Bedside Study"],
    "Nursing Note": ["Nursing Note", "RN Shift Note", "Nursing Progress Note"],
    "Outpatient PCP Visit": ["Office Visit", "Primary Care Clinic Note", "OFFICE VISIT"],
    "Cardiology Follow-up": ["Heart Failure Clinic Visit", "Cardiology Office Visit", "HF CLINIC NOTE"],
    "Cardiology Clinic Visit": ["Heart Failure Clinic Visit", "Cardiology Office Visit", "HF CLINIC NOTE"],
    "Endocrinology Visit": ["Endocrinology Clinic Note", "Diabetes Clinic Visit", "ENDOCRINOLOGY OFFICE VISIT"],
    "Telephone Encounter": ["Telephone Encounter", "Phone Note", "TELEPHONE CALL"],
    "Communication Body": ["Patient Portal Message", "Patient Message", "Portal Message"],
    "Letter": ["Letter", "Correspondence", "Clinic Letter"],
    "Patient Instructions": ["After Visit Summary - Discharge Instructions", "DISCHARGE INSTRUCTIONS",
                             "Patient Discharge Instructions"],
    "NULL": ["Scanned Document", "Outside Records", "Chart Documentation"],
}
PATIENT_FACING = {"Patient Instructions", "Communication Body"}


# ---------------------------------------------------------------------------
# Small formatters
# ---------------------------------------------------------------------------
def fmt_date(d: date, f: str) -> str:
    return {"mdY": f"{d.month:02d}/{d.day:02d}/{d.year}", "mdy": f"{d.month}/{d.day}/{d.year % 100:02d}",
            "mdY1": f"{d.month}/{d.day}/{d.year}", "dbY": f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}",
            "bdY": f"{MONTHS[d.month - 1]} {d.day}, {d.year}", "iso": d.isoformat()}[f]


def fmt_time(t: time, f: str) -> str:
    return f"{t.hour:02d}{t.minute:02d}" if f == "mil" else f"{t.hour:02d}:{t.minute:02d}"


def fmt_phone(phone: str, style: int) -> str:
    area, line = phone[1:4], phone[-8:]
    return [phone, f"{area}-{line}", f"{area}.{line.replace('-', '.')}"][style % 3]


def split_sentences(par: str) -> list[str]:
    safe = re.sub(r"\b(Mr|Ms|Dr|vs|approx)\. ", r"\1§ ", par)
    return [s.replace("§", ".") for s in re.split(r"(?<=[.!?\"])\s+(?=[A-Z(#\"⟦])", safe) if s.strip()]


def cap_first(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


class Clinician:
    def __init__(self, cid, first, last, cred, role, service, style):
        self.id, self.first, self.last, self.cred, self.role, self.service, self.style = (
            cid, first, last, cred, role, service, style)

    @property
    def full(self) -> str:
        return f"{self.first} {self.last}"

    @property
    def dr(self) -> str:
        return f"Dr. {self.last}" if self.cred in ("MD", "DO") else f"{self.first} {self.last}, {self.cred}"


# ---------------------------------------------------------------------------
# The styler
# ---------------------------------------------------------------------------
class Styler:
    def __init__(self, seed: int, n_patients: int, patient_names: list[str], famous: set[str],
                 extra_pools: list[tuple[list[str], list[str]]]):
        self.rng = random.Random(seed * 7919 + 17)
        rng = self.rng
        self.phones = [f"({a}) 555-01{n:02d}" for a in AREA_CODES for n in range(100)]
        rng.shuffle(self.phones)
        p_last = {n.split(",")[0].strip() for n in patient_names}
        p_first = {n.split(",")[1].strip() for n in patient_names}
        pools = CLINICIAN_POOLS + extra_pools
        used = set()
        self.roster: dict[str, list[Clinician]] = {}
        cid = 1
        for role, service, creds, (lo, per) in ROLES:
            self.roster[role] = []
            for _ in range(max(lo, -(-n_patients // per))):
                for _ in range(1000):
                    lasts, firsts = rng.choice(pools)
                    last, first = rng.choice(lasts), rng.choice(firsts)
                    if (last not in p_last and first not in p_first and last not in used and first != last
                            and f"{last}, {first}" not in famous):
                        break
                used.add(last)
                c = Clinician(f"CL-{cid:03d}", first, last, rng.choice(creds), role, service, self._style(role))
                self.roster[role].append(c)
                cid += 1
        self.clinic_phone = {k: self.phones.pop() for k in ("HF", "CARD", "ENDO", "MAIN")}
        for c in self.roster["PCP"]:
            self.clinic_phone[c.id] = self.phones.pop()
        self.units = [("4 West", 4), ("5 East", 5), ("6 North", 6), ("Cardiac Step-Down 7B", 7), ("3 South Tele", 3)]

    def _style(self, role: str) -> dict:
        r = self.rng
        terse_base = {"ED": 0.7, "RN": 0.65, "RES": 0.55, "HOSP": 0.45, "APP": 0.5, "CARD": 0.4, "FELLOW": 0.5,
                      "PCP": 0.4, "ENDO": 0.35, "HFRN": 0.5}[role]
        return {
            "terse": min(0.95, max(0.05, r.gauss(terse_base, 0.2))),
            "sections": r.random() < {"RN": 0.35, "HFRN": 0.2}.get(role, 0.75),
            "header": r.randrange(4), "label": r.randrange(3), "ap": r.randrange(3), "list": r.randrange(3),
            "route": r.random() < 0.5, "brand": r.choice([0.0, 0.0, 0.3, 0.7]), "qhs": r.random() < 0.5,
            "date": r.choice(["mdY", "mdY", "mdy", "mdY1", "dbY", "bdY", "iso"]),
            "time": r.choice(["colon", "mil"]), "typo": r.choice([0, 0, 0.3, 0.6, 1.2]),
            "dictated": r.random() < 0.15, "mr_period": r.random() < 0.75, "pt_word": r.random() < 0.6,
            "sig": r.randrange(4), "lower_case": r.random() < 0.12, "phone": r.randrange(3),
            "age": r.randrange(4),
        }

    # ----- per patient and per stay -----
    def setup_patient(self, p: dict) -> None:
        r = self.rng
        p["Phone"] = self.phones.pop()
        p["_care"] = {"PCP": r.choice(self.roster["PCP"]), "CARD": r.choice(self.roster["CARD"]),
                      "ENDO": r.choice(self.roster["ENDO"]), "HFRN": r.choice(self.roster["HFRN"])}

    def start_stay(self, p: dict, admit: date, notes: list) -> dict:
        r = self.rng
        unit, floor = r.choice(self.units)
        team = r.random()
        arrival = None
        for nt, _, when, text in notes:
            m = re.search(r"around (\d{1,2}):(\d{2})", text)
            if nt == "Nursing Note" and when == admit and m:
                arrival = time(int(m.group(1)), int(m.group(2)))
        if arrival:
            mins = max(15, arrival.hour * 60 + arrival.minute - r.randint(180, 420))
        else:
            mins = r.randint(6 * 60, 19 * 60)
        return {"unit": unit, "room": f"{floor}{r.randint(1, 30):02d}{r.choice('AB')}",
                "ed_bed": f"ED Pod {r.choice('ABCD')}, Bed {r.randint(1, 24)}",
                "ed": r.choice(self.roster["ED"]), "attendings": r.sample(self.roster["HOSP"], 2),
                "resident": r.choice(self.roster["RES"]) if team < 0.5 else None,
                "app": r.choice(self.roster["APP"]) if 0.5 <= team < 0.7 else None,
                "admit": admit, "ed_time": time(mins // 60, mins % 60), "arrival": arrival,
                "echo": (r.choice(self.roster["FELLOW"]), p["_care"]["CARD"])}

    # ----- main entry -----
    def style(self, p: dict, note_type: str, service: str, when: date, clean: str, enc_num: int,
              stay: dict | None, dc: date | None, dob: date) -> tuple[str, dict, list]:
        r = self.rng
        body = clean
        m = ID_LINE.match(clean)
        if m and "MRN" in m.group(0):
            body = clean[m.end():]
        author, cosigner = self._author(p, note_type, service, when, stay)
        st = author.style if author else {"terse": 0.0, "sections": False, "header": r.randrange(4), "label": 0,
                                          "ap": 0, "list": 2, "route": False, "brand": 0.0, "qhs": False,
                                          "date": "mdY", "time": "colon", "typo": 0, "dictated": False,
                                          "mr_period": True, "pt_word": False, "sig": 0, "lower_case": False,
                                          "phone": 0, "age": 0}
        facing = note_type in PATIENT_FACING or note_type == "Letter"
        when_t = self._clock(note_type, body, when, stay)
        phi: list[tuple[str, str]] = []
        dates = []

        def D(d: date, f: str | None = None) -> str:
            s = fmt_date(d, f or st["date"])
            dates.append(s)
            return s

        # dates in the body
        body = re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b",
                      lambda mm: D(date(int(mm.group(1)), int(mm.group(2)), int(mm.group(3)))), body)
        if not facing:
            body = self._rewrite(p, body, note_type, st, author)
        else:
            body = self._facing(p, body, note_type, st, author)
        if st["typo"] and not facing and author:
            body = self._typos(body, st["typo"])

        header = self._header(p, note_type, service, when, when_t, enc_num, stay, dc, dob, st, D, author)
        sig = self._signature(note_type, author, cosigner, when, when_t, st, D, stay)
        text = (header + body.strip() + ("\n\n" + sig if sig else "")).strip()
        if st["lower_case"] and not facing:
            text = re.sub(r"(?m)^(HPI|PMH|PE|ROS|SHx|FHx|Labs|Plan|Dispo|Meds)\b", lambda x: x.group(1).lower(), text)

        # identifiers present in this note, for the annotation sheet
        last, first = [s.strip() for s in p["Name"].split(",")]
        phi += [("PATIENT", last), ("PATIENT", last.upper()), ("PATIENT", first), ("PATIENT", first.upper())]
        phi += [("DATE", s) for s in set(dates)]
        for c in self._mentioned(p, stay):
            phi += [("STAFF", f"{c.first} {c.last}"), ("STAFF", f"{c.last}, {c.first}"), ("STAFF", c.last),
                    ("STAFF", c.first)]
        mrn = str(p["MRN"])
        phi += [("MRN", mrn.zfill(10)), ("MRN", mrn.zfill(9)), ("MRN", mrn)]
        phi += [("ACCOUNT", f"10{enc_num:08d}"), ("ACCOUNT", f"{enc_num:09d}")]
        for ph in [p["Phone"]] + list(self.clinic_phone.values()):
            phi += [("PHONE", fmt_phone(ph, k)) for k in range(3)]
        if stay:
            phi += [("LOCATION", f"{stay['unit']}, Rm {stay['room']}"), ("LOCATION", stay["ed_bed"]),
                    ("LOCATION", f"Rm {stay['room']}")]
        age = (when.year - dob.year) - ((when.month, when.day) < (dob.month, dob.day))
        if age >= 90:
            phi += [("AGE", str(age))]
        spans = annotate(text, phi)
        meta = {"Author": f"{author.full}, {author.cred}" if author else "",
                "Author_ID": author.id if author else "",
                "Author_Role": author.role if author else "", "Note_Time": when_t.strftime("%H:%M")}
        return text, meta, spans

    # ----- who wrote it -----
    def _author(self, p, note_type, service, when, stay):
        role = SERVICE_ROLE.get(service, "HIM")
        care, r = p["_care"], self.rng
        if role == "ED":
            return (stay["ed"] if stay else r.choice(self.roster["ED"])), None
        if role == "TEAM":
            if not stay:
                return r.choice(self.roster["HOSP"]), None
            att = stay["attendings"][0 if (when - stay["admit"]).days < 7 else 1]
            if note_type == "Patient Instructions":
                return (stay["resident"] or stay["app"] or att), None
            if stay["resident"]:
                return stay["resident"], att
            if stay["app"] and note_type == "Progress Note":
                return stay["app"], att
            return att, None
        if role == "RN":
            return r.choice(self.roster["RN"]), None
        if role == "ECHO":
            return (stay["echo"] if stay else (r.choice(self.roster["FELLOW"]), care["CARD"]))
        if role in ("CARD", "PCP", "ENDO", "HFRN"):
            return care[role], None
        return None, None

    def _mentioned(self, p, stay):
        out = list(p["_care"].values())
        if stay:
            out += [stay["ed"], *stay["attendings"], *stay["echo"]] + [c for c in (stay["resident"], stay["app"]) if c]
        out += self.roster["RN"]
        return out

    # ----- clock -----
    def _clock(self, nt, body, when, stay) -> time:
        r = self.rng

        def rnd(a, b):
            m = r.randint(a, b)
            return time(m // 60, m % 60)
        if stay and when == stay["admit"]:
            ed = stay["ed_time"].hour * 60 + stay["ed_time"].minute
            if nt == "ED Note":
                return stay["ed_time"]
            if nt == "H&P Note":
                return rnd(min(ed + 120, 23 * 60), min(ed + 300, 23 * 60 + 50))
            m = re.search(r"around (\d{1,2}):(\d{2})", body)
            if nt == "Nursing Note" and m:
                a = int(m.group(1)) * 60 + int(m.group(2))
                return rnd(min(a + 15, 23 * 60 + 50), min(a + 50, 23 * 60 + 59))
        if nt == "Nursing Note":
            if body.startswith("Night shift"):
                return rnd(330, 405)
            if "Discharge teaching" in body:
                return rnd(660, 900)
            return rnd(1050, 1125)
        window = {"Progress Note": (450, 750), "Discharge Summary": (600, 960), "Patient Instructions": (600, 960),
                  "Assessment & Plan Note": (780, 1020), "Procedure Note": (540, 960)}.get(nt, (480, 990))
        return rnd(*window)

    # ----- header -----
    def _header(self, p, nt, service, when, t, enc, stay, dc, dob, st, D, author) -> str:
        r = self.rng
        last, first = [s.strip() for s in p["Name"].split(",")]
        age = (when.year - dob.year) - ((when.month, when.day) < (dob.month, dob.day))
        sex = p["Sex"]
        titles = TITLES.get(nt, [nt])
        svc = "Diabetes" if service == "Endocrinology" else service
        hd = (when - stay["admit"]).days + 1 if stay else 1
        title = titles[st["header"] % len(titles)].format(hd=hd, svc=svc, SVC=svc.upper())
        tf = fmt_time(t, st["time"])
        mrn = str(p["MRN"])
        loc = (stay["ed_bed"] if nt == "ED Note" else f"{stay['unit']}, Rm {stay['room']}") if stay else ""
        if nt == "Letter":
            return f"{D(when)}\n\nRE: {first} {last}   DOB: {D(dob, 'mdY')}   MRN: {mrn}\n\n"
        if nt == "Communication Body":
            return f"{title}\nFrom: {first} {last} (MRN {mrn})   Received: {D(when, 'mdY')} {tf}\n\n"
        if nt == "Patient Instructions":
            return (f"{title}\n{first} {last}   DOB: {D(dob, 'mdY')}   MRN: {mrn}\n"
                    f"Discharge date: {D(when, 'mdY')}\n\n")
        if nt == "NULL":
            return f"{title} - {D(when, 'mdY')}\nPatient: {last.upper()}, {first.upper()}   MRN {mrn}\n\n"
        if nt == "Telephone Encounter":
            return (f"{title}\n{last}, {first}   MRN# {mrn}   {D(when, 'mdY')} {tf}\n"
                    f"Contact: patient at {fmt_phone(p['Phone'], st['phone'])}\n\n")
        h = st["header"]
        extra = ""
        if nt == "Discharge Summary" and stay:
            pcp = p["_care"]["PCP"]
            att = stay["attendings"][0 if (dc - stay["admit"]).days < 7 else 1]
            extra = (f"Admission Date: {D(stay['admit'], 'mdY')}\nDischarge Date: {D(dc, 'mdY')}\n"
                     f"Attending: {att.full}, {att.cred}\n"
                     f"PCP: {pcp.full}, {pcp.cred}\n")
        if h == 0:
            return (f"{title}\nPatient: {last.upper()}, {first.upper()}   MRN: {mrn}   DOB: {D(dob, 'mdY')}   "
                    f"Age/Sex: {age} {sex}\nDate of Service: {D(when, 'mdY')} {tf}" + (f"   Location: {loc}" if loc else "")
                    + f"\nCSN: 10{enc:08d}\n{extra}\n")
        if h == 1:
            return (f"{last}, {first}  |  MRN#{mrn}  |  {age}yo {sex}  |  {D(when, 'mdY')}\n{title}\n{extra}\n")
        if h == 2:
            return (f"{title} -- {D(when, 'dbY')} {tf}\n{last.upper()}, {first.upper()} (MR# {mrn.zfill(10)})  "
                    f"DOB {D(dob, 'dbY')}\nFIN {enc:09d}" + (f"   {loc}" if loc else "") + f"\n{extra}\n")
        return (f"{title}\n{extra}\n") if extra or r.random() < 0.6 else ""

    # ----- signature -----
    def _signature(self, nt, a, co, when, t, st, D, stay) -> str:
        if a is None:
            return ""
        r = self.rng
        dt = datetime.combine(when, t) + timedelta(minutes=r.randint(10, 360 if nt in ("H&P Note", "Discharge Summary")
                                                                    else 150))
        sd, stt = D(dt.date(), st["date"] if st["date"] != "iso" else "mdY"), fmt_time(dt.time(), st["time"])
        lines = []
        if st["dictated"] and nt not in PATIENT_FACING:
            lines.append("This note was created with voice recognition software. Please excuse any transcription errors.")
        cred = a.cred + (f" (PGY-{r.randint(1, 3)})" if a.role == "RES" else "")
        k = st["sig"]
        if nt == "Patient Instructions":
            lines.append(f"Provider: {a.full}, {a.cred}")
        elif nt == "Letter":
            pass
        elif k == 0:
            lines.append(f"Electronically signed by {a.full}, {cred} on {sd} at {stt}")
        elif k == 1:
            lines.append(f"{a.full}, {cred}\n{a.service}\nSigned {sd} {stt}")
        elif k == 2:
            lines.append(f"--\n{a.full} {cred}\nPager {r.randint(1000, 9999)}")
        else:
            lines.append(f"Signed: {a.last}, {a.first} {cred}  {sd} {stt}")
        if co is not None:
            dt2 = dt + timedelta(minutes=r.randint(30, 600))
            sd2, st2 = D(dt2.date(), "mdY"), fmt_time(dt2.time(), "colon")
            who = f"Dr. {a.last}" if a.role == "RES" else a.full
            if nt == "Procedure Note":
                lines.append(f"Attending interpretation: images personally reviewed; agree with the findings above. "
                             f"{co.full}, {co.cred} {sd2} {st2}")
                return "\n".join(lines)
            lines.append(r.choice([
                f"Attending attestation: I saw and examined the patient with {who}, reviewed the note above and "
                f"agree with the findings and plan as documented. {co.full}, {co.cred} {sd2} {st2}",
                f"I have seen and evaluated the patient and agree with the plan as outlined by {who}. "
                f"-- {co.full}, {co.cred}, {sd2}",
                f"Attending note: seen and examined, discussed with {who}; agree with A/P. {co.last}, {co.first} {co.cred}",
            ]))
        return "\n".join(lines)

    # ----- body rewriting (clinician-facing) -----
    def _rewrite(self, p, body, nt, st, author) -> str:
        r = self.rng
        meds: list[tuple[str, list[str]]] = []

        def take(mm):
            meds.append((mm.group(1), [x.strip() for x in mm.group(2).split("; ") if x.strip()]))
            return f"{mm.group(1)} ⟦M{len(meds) - 1}⟧."
        body = re.sub(r"((?:[Dd]ischarge medications are|medications at home are|current medications are|"
                      r"[Hh]e takes|[Ss]he takes|medicines now are:|medicine list is|medications are|"
                      r"After today (?:his|her) medications are)) (.+?)\.(?=\s|$)", take, body)
        brands = {d for d in BRAND if r.random() < st["brand"]}
        fam = FAMILY.get(nt)
        self._labels = []
        if fam and st["sections"] and author:
            body = self._sectionize(p, body, fam, st)
        body = self._shorthand(p, body, st, brands)
        body = re.sub(r"\u27eaL(\d+)\u27eb", lambda m: self._labels[int(m.group(1))], body)
        return self._restore_meds(body, meds, st, brands, sectioned=bool(fam and st["sections"]))

    def _shorthand(self, p, body, st, brands) -> str:
        r = self.rng
        for pat, choices in SHORTHAND:
            if r.random() < st["terse"]:
                pick = r.choice(choices)
                body = re.sub(pat, lambda m: (cap_first(pick) if m.group(0)[:1].isupper() and pick[:1].isalpha()
                                              else pick) if r.random() < 0.9 else m.group(0), body,
                              flags=re.I)
        # age and sex
        sexw = {"M": ("M", "male", "man"), "F": ("F", "female", "woman")}[p["Sex"]]

        def age_form(m):
            a = m.group(1)
            if r.random() > st["terse"] + 0.2:
                return m.group(0)
            return [f"{a} yo {sexw[0]}", f"{a}{sexw[0]}", f"{a} y/o {sexw[1]}", f"{a}-year-old {sexw[1]}"][st["age"]]
        body = re.sub(r"\b(\d{2,3})-year-old (man|woman|gentleman|lady)\b", age_form, body)
        # names
        if st["pt_word"]:
            body = re.sub(r"\b(Mr|Ms)\. ([A-Z][\w'À-ſ-]+)",
                          lambda m: "pt" if r.random() < st["terse"] * 0.6 else m.group(0), body)
        if not st["mr_period"]:
            body = re.sub(r"\b(Mr|Ms)\. ", r"\1 ", body)
        # brand names in prose
        for d in brands:
            body = re.sub(rf"\b{re.escape(d)}\b", BRAND[d], body)
        # compact vitals
        if st["terse"] > 0.55:
            body = re.sub(r"(\b(?:T|temp|HR|BP|RR) [\d./]+(?: F)?)(?:,| and) (?=(?:T|temp|HR|BP|RR|SpO2|sat|O2 sat) \d)",
                          r"\1 ", body)
        body = re.sub(r"(^|[.!?:]\s+|\n|\u27eb:\s*)pt\b", lambda m: m.group(1) + "Pt", body)
        return body

    def _sectionize(self, p, body, fam, st) -> str:
        r = self.rng
        rules = RULES[fam]
        sections: list[tuple[str, list[str]]] = []
        cur = FIRST_SECTION[fam]
        in_ap = False
        for par in body.split("\n"):
            for s in split_sentences(par.strip()):
                if fam == "HP" and in_ap and not s.startswith("Plan:"):
                    sec = next((name for pat, name in PROBLEMS if re.search(pat, s)), None) or (
                        sections[-1][0] if sections and sections[-1][0].startswith("#") else "#main")
                    sec = sec if sec.startswith("#") else "#" + sec
                else:
                    sec = next((name for pat, name in rules if re.search(pat, s)), cur)
                    if fam == "HP" and sec == "A/P":
                        in_ap = True
                for pre in ("Assessment: ", "Plan: ", "Principal diagnosis: ", "Hospital course: ",
                            "Medication changes: ", "Vitals: ", "Labs: ", "Work-up: "):
                    if s.startswith(pre) and sec in ("A/P", "Plan", "Principal", "Course", "Changes", "Vitals", "Labs"):
                        s = cap_first(s[len(pre):])
                if sections and sections[-1][0] == sec:
                    sections[-1][1].append(s)
                else:
                    sections.append((sec, [s]))
                cur = sec if not sec.startswith("#") else cur
        merged: dict[str, list[str]] = {}
        for sec, sents in sections:
            if sec.startswith("#"):
                merged.setdefault(sec, []).extend(sents)
            else:
                merged.setdefault(sec, []).extend(sents)
        order = CANON.get(fam)
        keys = list(merged)
        if order:
            keys.sort(key=lambda k: order.index(k) if k in order else len(order))
        sections = [(k, merged[k]) for k in keys]
        hf = p["HF_Type"].split()[0]
        main_prob = {"HFrEF": ["Acute on chronic systolic HF (HFrEF)", "ADHF - HFrEF", "Acute on chronic HFrEF"],
                     "HFpEF": ["Acute on chronic diastolic HF (HFpEF)", "ADHF - HFpEF", "Acute on chronic HFpEF"],
                     "HFmrEF": ["Acute on chronic HFmrEF", "ADHF - HFmrEF", "Acute on chronic HF, mildly reduced EF"]
                     }.get(hf, ["ADHF"])[st["ap"]]
        def L(text):
            self._labels.append(text)
            return f"\u27eaL{len(self._labels) - 1}\u27eb"
        out, n_prob = [], 0
        for sec, sents in sections:
            if sec.startswith("#"):
                n_prob += 1
                prob = L(main_prob if sec == "#main" else sec[1:])
                txt = " ".join(sents)
                out.append([f"# {prob}: {txt}", f"{n_prob}. {prob}\n" + "\n".join("  - " + s for s in sents),
                            f"{prob} - {txt}"][st["ap"]])
                continue
            label = L(LABELS.get(sec, (sec.upper(), sec, sec))[st["label"]])
            if sec == "A/P" and fam == "HP":
                out.append(label + ":" + (" " + " ".join(sents) if sents else ""))
                continue
            if sec in LIST_SECTIONS and len(sents) == 1 and "⟦M" in sents[0]:
                tok = re.search(r"⟦M\d+⟧", sents[0]).group(0)
                rest = sents[0].replace(tok, "")
                if not re.search(r"\d", rest) and len(rest.split()) < 9:
                    out.append(f"{label}:\n{tok}→LIST")
                    continue
            if sec == "Recs" or (sec in ("Changes", "Follow-up") and st["list"] != 2):
                out.append(f"{label}:\n" + "\n".join(f"{i}. {s}" if st["list"] == 0 else f"- {s}"
                                                       for i, s in enumerate(sents, 1)))
                continue
            sep = "\n" if st["label"] == 0 else " "
            out.append(f"{label}:{sep}{' '.join(sents)}")
        return "\n\n".join(out) if r.random() < 0.7 else "\n".join(out)

    def _restore_meds(self, body, meds, st, brands, sectioned) -> str:
        def item(m: str) -> str:
            for d in sorted(BRAND, key=len, reverse=True):
                if m.lower().startswith(d) and d in brands:
                    m = (BRAND[d] + m[len(d):]) if st["list"] != 1 else f"{d} ({BRAND[d]}){m[len(d):]}"
                    break
            if st["route"] and not re.search(r"inhal|units|puffs", m):
                m = re.sub(r"( (?:mg|mEq))( )", r"\1 PO\2", m, count=1)
            if st["qhs"]:
                m = re.sub(r"\bnightly\b", "qhs", m)
            return m

        def rep(mm):
            k = int(mm.group(1))
            items = [item(x) for x in meds[k][1]]
            if mm.group(2):  # vertical list
                return "\n".join([f"{i}. {x}" for i, x in enumerate(items, 1)] if st["list"] == 0
                                 else [f"- {x}" for x in items] if st["list"] == 1 else items)
            return ("; " if st["list"] != 2 else ", ").join(items)
        body = re.sub(r"⟦M(\d+)⟧(→LIST)?", rep, body)
        return body

    # ----- patient-facing text: identifiers and signatures only -----
    def _facing(self, p, body, nt, st, author) -> str:
        if nt == "Patient Instructions":
            body += (f" If you have questions, call the heart failure clinic at "
                     f"{fmt_phone(self.clinic_phone['HF'], st['phone'])}.")
        if nt == "Letter":
            care = p["_care"]
            body = body.replace("Dear colleague,", f"Dear {care['PCP'].dr},")
            body = re.sub(r"^(Dear [^,]+,) ", r"\1\n\n", body)
            who = care["ENDO"] if "Endocrinology" in body else care["CARD"]
            line = self.clinic_phone["ENDO" if who is care["ENDO"] else "CARD"]
            body = re.sub(r" ?Sincerely, (.+?)$", lambda m: f"\n\nSincerely,\n\n{who.full}, {who.cred}\n{m.group(1)}\n"
                                                         f"Tel {fmt_phone(line, st['phone'])}", body.strip())
        return body

    # ----- typos -----
    def _typos(self, body, rate) -> str:
        r = self.rng
        n = sum(r.random() < rate / 3 for _ in range(3))
        words = [m for m in re.finditer(r"\b[a-z]+\b", body) if m.group(0) in TYPOS
                 and "⟦" not in body[max(0, m.start() - 3):m.end() + 3]]
        for m in sorted(r.sample(words, min(n, len(words))), key=lambda x: -x.start()):
            body = body[:m.start()] + TYPOS[m.group(0)] + body[m.end():]
        return body


def annotate(text: str, phi: list[tuple[str, str]]) -> list[tuple[str, int, int, str]]:
    """Every occurrence of each identifier string; longer matches win where they overlap."""
    found = []
    for typ, s in phi:
        if not s or len(s) < 2:
            continue
        for m in re.finditer(rf"(?<![\w/]){re.escape(s)}(?![\w/])", text):
            found.append((m.start(), m.end(), typ, s))
    found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    out, end = [], -1
    for a, b, typ, s in found:
        if a >= end:
            out.append((typ, a, b, text[a:b]))
            end = b
    return out
