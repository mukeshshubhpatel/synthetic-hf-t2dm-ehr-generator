# Findings: synthetic HF + T2DM cohort (70 patients, 1,275 notes)

Checked on 2026-12-11 against `synthetic_hf_cohort_70patients_v2.xlsx`.
Full detail: `output/cohort_analytics_report.md` and `output/cohort_analytics_results.xlsx`.
Re-run any time: `python analysis/cohort_analytics.py synthetic_hf_cohort_70patients_v2.xlsx`

## Bottom line

The data is internally correct. 57 of 57 pass/fail checks pass, and both existing checkers pass
(audit: no issues; clinical verification: 0 errors, 10 of 10 real-world benchmarks in range).
The weak spots are realism and SDOH coverage, not correctness: 8 warnings, listed below.

## What was verified (all pass)

- **Integrity:** unique IDs, MRNs and names; every note links to a real patient with the right MRN;
  note and encounter counts match; no missing values.
- **Dates:** age matches date of birth; length of stay matches admit and discharge dates; every
  inpatient note falls inside the admission; one H&P, ED note and discharge summary per patient.
- **Derived values:** BMI and eGFR (CKD-EPI 2021, baseline and discharge) recalculate correctly; HF
  type matches EF; CKD stage matches eGFR; every patient has T2DM; weight falls during diuresis.
- **Ranges:** 18 vital signs and labs all within physiologic limits.
- **Notes vs structured data:** the H&P quotes the same age, EF, BP, heart rate, BNP, weight, BMI,
  creatinine, home medicines, name and smoking status as the Patients sheet, for all 70 patients.
- **SDOH consistency:** each patient's living situation is the same in every note.

## SDOH profile (extracted from notes; no structured SDOH fields exist)

| Domain | What the data shows |
| --- | --- |
| Living situation | with spouse 24, alone 23, with daughter 23 |
| Occupation | retired truck driver 17, part-time cashier 16, retired 13, retired teacher 9, not stated 15 |
| Smoking | never 36, former 34, **current 0** |
| Alcohol | none 25, weekly 24, rarely 21 |
| Cost / transportation barrier | 18 patients (26%) |
| Insurance prior-authorization delay | 38 patients (SGLT2 inhibitor held) |
| Social work for medication cost | 18 patients |
| High-sodium diet | 7 patients |
| Drug use | "does not use drugs" for all 70 |
| Function at admission | "independent in daily activities" for all 70 |

**Not captured at all:** race/ethnicity, insurance/payer type, preferred language, education or
health literacy, income, housing stability, food insecurity.

## Warnings (realism)

1. **No current smokers** (real HF cohorts: about 10-20%).
2. **No variation in drug use or function**: every patient has the same answer.
3. **HbA1c only 7.0-10.0%**: no well-controlled diabetes (real T2DM: often 30-50% below 7%).
4. **Length of stay only 3-9 days**: no short or long stays.
5. **BNP tops out at 2,773 pg/mL**: severe HFrEF often goes higher.
6. **Ambiguous wording in 16 H&P notes**: "lives with his daughter, a retired truck driver" reads as
   if the daughter is the retired driver.
7. **Broken phrasing in 4 H&P notes**: "presents with can't breathe lying down that has progressed".
8. **Only 3 occupations and 3 living situations** across 70 patients.

## Other observations

- Clinical patterns look realistic: HFpEF patients are oldest (median 75) with the highest BMI;
  HFrEF has the lowest EF (median 29.5%) and highest BNP (median 1,688).
- Patients with a cost/transportation barrier stayed longer (median 7.5 vs 6 days). This is
  descriptive only: groups are small and the data is synthetic.
- HFrEF discharge therapy: beta-blocker 100%, ARNI/ACEi/ARB 96%, SGLT2i 77%, MRA 15%.

## Tooling issue found

`audit_cohort_v2.py` and `verify_clinical_accuracy.py` crash on the current workbook. It is missing
the `Note_Date` and `Discharge_Date` note columns and the `Source` patient column that the generator
writes, so the file appears to have been edited after generation. Both checkers passed once those
columns were rebuilt in a temporary copy (`Note_Date` = `Encounter_Date`; `Source` from the
50-patient base file). The workbook itself was not changed.

## Suggested generator changes

Add structured SDOH fields (race/ethnicity, payer, language, housing, food security); allow current
smokers, substance use and functional limits; widen HbA1c, LOS and BNP ranges; fix the two wording
templates above.
