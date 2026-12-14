# MIMIC-shaped synthetic HF + T2DM cohort

## Summary

This folder makes fictional heart failure and type 2 diabetes patients whose demographics, social factors,
comorbidities and hospital patterns follow the overall make-up of a MIMIC-IV cohort. Each patient has a full
chart: clinic visits, hospital stays, readmissions within a year, and notes written the way real clinicians write
them. No real person is behind any record, and every note is checked for clinical accuracy.

Fictional heart failure + type 2 diabetes patients built with the same clinical engine as
`../EHR_synth_dec_1_v2.py` (this repo's v2 engine). The difference is that demographics, SDOH,
comorbidities, HF subtype, length of stay, and admission and discharge patterns follow
cohort-level MIMIC-IV percentages.

All patients are fictional. No MIMIC record is copied: the generator only reads aggregate
shares (for example the share of patients on Medicare) from `mimic_targets.json`, which is not in this
repository. The MIMIC figures themselves are not published here: workbooks show synthetic shares only.

## Synthetic identity

- Every `Patients` row has `Synthetic_Record` = "Yes - fictional patient, not derived from any real person".
- Names are drawn at random from first-name and surname pools, with no duplicates in a cohort, and a blocklist
  removes famous names. A common pairing such as "Luis Santiago" can still match some real person by chance; no
  record is linked to one.
- MRNs, IDs (`MS-0001`...), dates of birth and all clinical values are generated.
- Clinicians come from a generated roster (`Clinicians` sheet, each marked fictional). Their surnames never match a
  patient's, and famous names are blocked.
- Phone numbers use only 555-0100 to 555-0199, the range reserved for fiction. Notes contain no hospital or clinic
  names, street addresses, emails, URLs or SSNs; locations are generic ("5 East, Rm 512B", "ED Pod B, Bed 23").
- The study ID (`MS-0001`) stays in the structured columns and does not appear in the realistic note text.
- `verify_all_clinical.py` checks all of this note by note.

## Realistic note text

`Note_Text` reads like a real chart; `Note_Text_Clean` keeps the engine's canonical version.
- Each note type has EHR headers in several layouts: name in different forms, MRN as `MRN: 8216016`, `MRN#8216016`
  or `MR# 0008216016`, DOB, age/sex (`63 M`, `63yo M`), CSN or FIN, location, date and time of service. Some notes
  have no header.
- Each of 62 fictional clinicians writes in their own style:
  - prose, or labelled sections: HPI/PMH/SHx/ROS/PE/Labs, a numbered A&P problem list, SOAP for progress notes,
    DAR for nursing, Indication/Findings for echo
  - shorthand (`56 yo M`, `SOB`, `w/o`, `Cr`, `I/O`, `afib`, `d/c`) and compact vitals (`T 98.5 HR 80 BP 130/65 RR 24`)
  - brand names (Lasix, Eliquis) and route (`PO`, `qhs`); vertical, numbered or inline medication lists
  - date format (08/09/2021, 8/9/21, 09-Aug-2021, Aug 9, 2021, ISO) and 24-hour or military time
- Notes end with a signature (with pager, service or timestamp), a resident or NP note with an attending attestation,
  a voice-recognition disclaimer, and occasional typos (`teh`, `adn`, `wieght`). Letters are addressed to the
  patient's PCP and signed by the cardiologist.
- In the 50-patient file, 56% of notes use section labels, 24% have a typo, 10% use brand names and 43% carry an
  attestation.
- `PHI_Annotations` gives the character offsets of every identifier in `Note_Text`: PATIENT, STAFF, MRN, ACCOUNT,
  DATE, PHONE, LOCATION, and AGE over 89. In the 50-patient file that's 13,411 spans. The sheet makes the data
  usable for de-identification work.
- Styling uses its own random stream, so the clinical cohort is identical with or without it.

## Files

| File | Purpose |
| --- | --- |
| `profile_mimic_targets.py` | Builds the MIMIC-IV HF + T2DM cohort (same definition as `mimic_fidelity_check.py`) and writes aggregate percentages to `mimic_targets.json`. Categories under 11 patients are pooled (DUA rule). |
| `mimic_targets.json` | Aggregate targets. Derived from MIMIC, so it is git-ignored and must not be shared publicly. |
| `generate_mimic_synthetic.py` | Generates the cohort and writes an Excel workbook. |
| `note_style.py` | Rewrites each clean note as realistic, unstructured EHR text (see below). |
| `readmissions.py` | Readmissions within one year: count, timing, reason, LOS, notes and medication changes. |
| `audit_mimic_synthetic.py` | Runs the original v2 audit on the index stays, plus independent readmission checks. |
| `verify_all_clinical.py` | Independent clinical and identity check of every note and stay; writes `clinical_verification_<file>.xlsx`. |
| `mimic_synthetic_50patients.xlsx` | 50-patient cohort (seed 11). |
| `mimic_synthetic_5patients.xlsx` | 5-patient sample (seed 11). |

## What follows MIMIC

- Sex, age (MIMIC quantiles), race, ethnicity, preferred language, marital status, insurance
- Admission type and source, discharge location (home, home health, SNF, rehab)
- HF subtype (HFpEF, HFrEF, HFmrEF) and length of stay
- Comorbidity prevalence: AF, CAD, prior MI, CKD (and stage 4), COPD, OSA, obesity, dyslipidemia, anemia, gout, PAD, stroke, hypertension, smoking
- Correlations between age, sex and comorbidities (for example obesity with OSA, older age with AF and less obesity), using a Gaussian copula on the MIMIC correlation matrix
- Readmissions within one year: how many, how soon (including within 30 days) and why (heart failure, falls, diabetes, infections, AKI and others)

The cohort is planned with quota sampling: each category gets its MIMIC share of patients,
rounded, in random order. This keeps small cohorts close to the targets; pure random draws can
easily give 5 of 5 patients with COPD.

## The notes follow the SDOH

- Non-English speakers: interpreter use is documented in the ED, H&P, nursing and discharge-instruction notes.
- The social history states marital status, who the patient lives with, work or disability, and insurance. The family member named across the notes matches (a spouse only if married).
- The ED note's arrival story matches the admission source (EMS, walk-in, physician referral, outside-hospital transfer).
- The discharge summary, nursing discharge note and post-discharge calls match the discharge location. A patient sent to an SNF gets no home phone calls in the first two weeks.
- Names fit the patient's background (for example Russian surnames take the feminine form for women).

## Readmissions

Each readmission has an ED note, an H&P, one progress note per hospital day and a discharge
summary. It starts from the previous discharge: home medications are the last discharge list plus any change made at
a clinic visit before the readmission (for example losartan switched to sacubitril-valsartan, insulin glargine
started), with finished courses (antibiotics, potassium) removed. These appear in `Home_Meds_at_Admit` and
`Followup_Med_Changes_Before_Readmission`. Weight, creatinine and hemoglobin start from their last values.
Medication changes follow the same rules as the index stay:
- heart failure readmission: furosemide goes up one step (to at most 120 mg BID), the IV dose is at least the home oral
  dose, and empagliflozin is started if missing and eGFR is 20 or more
- furosemide goes down after AKI or volume depletion; spironolactone stops after hyperkalemia
- GI bleed: aspirin stopped, pantoprazole started, apixaban held with a documented restart plan
- metformin, apixaban and empagliflozin follow eGFR and age on the discharge date
- insulin changes only for patients on insulin
- COPD and AF readmissions only for patients with those conditions

Clinic follow-ups from the index stay that fall after the first readmission are removed, so no clinic note ignores
the hospital stay. The `Admissions` sheet lists every stay.

## Usage

```bash
python profile_mimic_targets.py --mimic-dir <path to MIMIC-IV hosp CSVs>   # once, needs MIMIC-IV access
python generate_mimic_synthetic.py --n 5 --seed 11
python generate_mimic_synthetic.py --n 50 --seed 11 --out mimic_synthetic_50patients.xlsx
python audit_mimic_synthetic.py mimic_synthetic_50patients.xlsx
python verify_all_clinical.py mimic_synthetic_50patients.xlsx
```

Workbook sheets: `Patients`, `Encounters_Notes`, `Admissions`, `PHI_Annotations`, `Clinicians`, `Validation`,
`Cohort_Distribution` (synthetic share for every field), `Cohort_Summary`, `Data_Dictionary`. Each run also writes
`mimic_comparison_<file>.xlsx` (synthetic vs. MIMIC target); it is MIMIC-derived, so it is git-ignored.

## Checks (50-patient cohort, seed 11)

- Engine rule check: 50 of 50 pass.
- Original v2 audit on the index stays: no issues. Readmission audit: no issues across 66 readmissions.
- Guideline verifier (`verify_clinical_accuracy.py`) on the index stays: 0 findings, and all real-world
  benchmarks are within band. That includes quadruple GDMT at discharge (10%). Some newly started drug classes
  are deferred to clinic with a documented reason, as registries report.
- `verify_all_clinical.py` (50 patients, 116 stays, 1,467 notes, 367 medication lists): 0 errors, 0 warnings.
  Clinical checks read `Note_Text_Clean`. It checks:
  - identity: no clinician or facility names, contact details or famous names; unique MRNs and names
  - patient: age vs date of birth in every note, title vs sex, BMI, interpreter documented only for non-English
    speakers, spouse only if married
  - vitals and labs in plausible ranges; every eGFR recomputed from creatinine, age and sex (CKD-EPI 2021)
  - every medication list: known drugs, label maximum doses, no duplicate classes, no NSAIDs, no DPP-4i with GLP-1 RA,
    aspirin and apixaban only with an indication, metformin, SGLT2i and MRA vs eGFR, apixaban dose criteria,
    beta-blocker in HFrEF
  - stays: LOS, no overlap, within 365 days, H&P home list and discharge list match the structured data, every drug
    carried over or explained, readmission reason matches labs, vitals and history
  - follow-up timing after the index discharge (HF call day 2-3, labs day 5-7, cardiology day 7-14, PCP day 16-30,
    endocrinology about day 90), none after a readmission, stated day counts match dates
  - realistic text against the clean text, note by note:
    - every number, date, medication item, drug and negation is kept, and no new date appears
    - age, sex, MRN, DOB, CSN/FIN and dates of service match the structured data
    - no other patient's identifiers; every clinician on the roster; phones in the fictional range
    - PHI annotations exact and complete
- Sensitivity: 11 planted errors (HR 210, wrong eGFR, wrong age, wrong title, a phone number, duplicate RAAS, a
  cardiology visit on day 33, a spouse for a single patient, metformin at eGFR 28, missing interpreter) were all caught.
  Twelve more planted in the realistic text were all caught: a changed potassium, a dropped "denies", a wrong age, a
  wrong DOB, another patient's MRN, a real-format phone number, a clinician not on the roster, a dropped discharge
  medication, a changed body date, a changed header date, a missing name annotation, and HR 210 in the clean text.

## Known limits

- COPD always implies former smoking (a clinical rule), so the COPD-smoking correlation is stronger than in
  MIMIC billing codes, which under-record smoking.
- At 50 patients, correlations, small language groups (no Spanish speaker in seed 11) and the readmission reason
  mix vary by chance; compare at larger n.
- Realistic text is rule based: sections come from sentence patterns, and typos come from a fixed list. It has no
  copy-forward text, no misspelled drug names, and no free-text abbreviations beyond the shorthand table.
- Brand names (Lasix, Eliquis and others) are real drug trademarks, as in real notes.
- Checks are rule based. They confirm internal consistency and guideline rules, not a clinician's full review.
- Hospice, long-term acute care and against-medical-advice discharges are pooled into home, home health, SNF and
  rehab, so home health runs higher than in MIMIC.
