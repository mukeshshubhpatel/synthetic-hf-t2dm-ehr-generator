# Synthetic Heart Failure + Type 2 Diabetes EHR Generator

## Summary

**The problem:** Building and testing clinical AI tools needs realistic patient records, but real records are protected. Many synthetic datasets are clinically nonsensical, for example a drug dose that ignores kidney function or a note that contradicts the lab values.

**What this project does:** It generates fictional heart failure + type 2 diabetes patients whose structured data and multi-day clinical notes agree with each other and follow real clinical guidelines. Separate tools then audit every record against guidelines and drug labels, and compare the cohort statistically with real MIMIC-IV patients.

**Built with:** Python, pandas, openpyxl, SciPy, scikit-learn, with optional local LLM checks via Ollama.

Generates a **clinically consistent, fully synthetic EHR cohort** of adults admitted with heart
failure (HF) who also have type 2 diabetes. It also includes independent tools that audit the
cohort's clinical accuracy and measure how closely it resembles real-world data (MIMIC-IV).

Synthetic EHRs let you build and demo clinical NLP, LLM and decision-support tools without
touching protected health information. These tools need records whose notes, labs,
medications and doses actually make clinical sense together, and that is what this generator
produces.

> All patients are fictional. Data is generated from clinical rules, **not** sampled or copied
> from any real dataset.

## What it generates

An Excel workbook with:

| Sheet | Contents |
| --- | --- |
| `Patients` | One row per patient: demographics, vitals, labs, EF, HF subtype, comorbidities, medications |
| `Encounters_Notes` | 2–8 encounters per patient with full notes: pre-admission visits, ED note, H&P, a daily progress note, discharge summary, follow-up |
| `Cohort_Summary` | Inclusion/exclusion waterfall |
| `Validation` | Per-patient rule-check results |

### Built-in clinical logic

There is one source of truth per patient, so notes and structured data always agree. Examples:

- eGFR by CKD-EPI 2021 (race-free) and CKD stage derived from it
- Metformin dosed by eGFR (full if ≥45, ≤1,000 mg/day at 30–44, stopped below 30)
- Apixaban dose reduction only when 2 of 3 criteria are met; no aspirin on top of an anticoagulant without ASCVD
- HFrEF discharge GDMT (beta-blocker, RAAS inhibitor, MRA, SGLT2i) with a documented reason for anything withheld
- Daily weight change matches net fluid balance; creatinine and potassium trend day by day

## Scripts

| Script | Purpose |
| --- | --- |
| `EHR_synth_dec_1_v2.py` | **Current generator.** Corrects and extends the 50-patient base cohort with new patients (default +20 → 70) |
| `EHR_synth_dec_1_v1.py` | First version (fixed six-note layout) |
| `audit_cohort_v2.py` | Independent audit that reads only the Excel output and re-checks every row and note |
| `verify_clinical_accuracy.py` | Guideline-based verification (AHA/ACC/HFSA, ADA, KDIGO, FDA labels): dose checks, data integrity, note cross-checks, realism bands, optional local-LLM triage. Also builds blinded clinician-review workbooks and scores them (Cohen's kappa) |
| `mimic_fidelity_check.py` | Statistical fidelity vs. a real MIMIC-IV HF + T2DM cohort: SMD, KS, Wasserstein, Jensen–Shannon, real-vs-synthetic classifier AUC, pMSE, correlation differences |
| `mimic_synthetic/` | **MIMIC-shaped cohort** built on the v2 engine: MIMIC-IV cohort make-up (from aggregate shares only), readmissions within a year, realistic unstructured notes with PHI annotations, and an independent clinical verifier. See `mimic_synthetic/README.md` |
| `analysis/cohort_analytics.py` | Independent analytics and verification: integrity, dates, recalculated BMI/eGFR, note-vs-structured agreement, SDOH extracted from notes, realism checks, charts. Findings: `analysis/FINDINGS.md` |

## Usage

```bash
pip install pandas numpy openpyxl scipy scikit-learn

python EHR_synth_dec_1_v2.py --new 20 --seed 7 --out synthetic_hf_cohort_70patients_v2.xlsx
python audit_cohort_v2.py synthetic_hf_cohort_70patients_v2.xlsx
python verify_clinical_accuracy.py check synthetic_hf_cohort_70patients_v2.xlsx
python mimic_fidelity_check.py --synthetic synthetic_hf_cohort_70patients_v2.xlsx --mimic-dir PATH/TO/MIMIC-IV/hosp
```

## Included data

- `synthetic_hf_cohort_50patients.xlsx`: base cohort
- `synthetic_hf_cohort_70patients_v2.xlsx`: current 70-patient cohort
- `verification_report_synthetic_hf_cohort_70patients_v2.xlsx`: verification results
- `mimic_synthetic/mimic_synthetic_50patients.xlsx` and `mimic_synthetic_5patients.xlsx`: MIMIC-shaped cohorts with readmissions and realistic notes, plus their verification reports

## MIMIC-IV note

`mimic_fidelity_check.py` needs credentialed [PhysioNet](https://physionet.org/content/mimiciv/)
access. No MIMIC data or MIMIC-derived reports are included in this repository. The script
reports only cohort-level statistics and suppresses counts below 11, as the MIMIC data use
agreement requires.

## Author

**Mukesh Kumar Patel** — [Portfolio](https://mukeshshubhpatel.github.io/Website/) ·
[LinkedIn](https://www.linkedin.com/in/mukesh-patel-413765154/)
