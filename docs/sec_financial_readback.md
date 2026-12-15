# Inspect financial facts and SEC filings

Open the existing database directly from the repository root.

```sh
sqlite3 -readonly data/stock_radar.sqlite
```

```text
.headers on
.mode box
.nullvalue NULL
```

The physical tables contain the projected fiscal and identity fields.
Canonical SEC admission maintains both tables in the same transaction.
The stored SEC filing FY/FP columns remain `fiscal_year` and `fiscal_period`.
Use SQL aliases `AS filing_fy` and `AS filing_fp` when showing them beside
`observation_fy` and `observation_fp`.

To reapply approved identity evidence, call
`SqliteCanonicalStore(path).refresh_sec_identity_projection()`.
This is an idempotent transaction over only the derived identity fields.

`ticker` is a historical security assignment verified for `identity_date`.
The identity date is the observation's period end for facts and the filing
date for filings. `company_name_reference_date` and `reference_ticker_date`
date the SEC mapping snapshot. These labels supply issuer context and carry
no historical availability claim. A reference ticker appears only for a
single, nonconflicting symbol in that snapshot. Multiple share classes keep
one issuer row with a NULL single ticker. `identity_status` distinguishes
missing evidence, unknown historical intervals, multiple candidates and
conflicting claims. For ticker searches, filter `ticker` for a historical
assignment or explicitly filter `reference_ticker` for snapshot lookup.
Filter `company_name` for the dated SEC issuer label. Search all symbols in a
multi-class snapshot with
`EXISTS (SELECT 1 FROM json_each(reference_ticker_candidates) WHERE value = 'JPM')`.
The candidates share the printed reference date and leave the fact row count
unchanged.

Python's `read_financial_periods()` and `read_sec_filings()` read the physical
tables. Values remain exact Decimal-compatible text in SQLite. The typed
readback also displays the SEC unit `USD/shares` as USD/share.

`filing_fy` and `filing_fp` preserve the raw Company Facts `fy` and `fp`.
`observation_fy` and `observation_fp` use the reporting-date anchors of the
economic period. An anchor requires a consistent filing focus where the
observation date matches the admitted filing's report date. Duration
classification requires an exact match to a fiscal start or the preceding
quarter end plus one day. The annual start can be corroborated by a unique
full-year duration from the associated 10-K. Source calendar frames are
preserved separately. Q1 observations use the quarter classification because
the standalone quarter and fiscal year to date cover the same dates.

Unknown or conflicting boundaries leave fiscal classification unresolved.
A row can have a verified economic period while its relationship to its
source filing is unresolved if the source filing has no admitted relational
parent. Comparative observations and repeated releases remain visible. All
admitted revisions remain queryable. Deriving periods confers no PIT eligibility.

Python callers can use `read_financial_periods(path, issuer_cik)` from
`stock_radar.ingestion.persistence.financial_readback`. This uses the same
query, returns Decimal values and typed dates, and retains the existing
verified-PIT requirement whenever an `as_of` cutoff is supplied.

```sql
-- A. All available companies, including issuers with several candidates
SELECT company_name, issuer_cik, reference_ticker, reference_ticker_date,
       reference_ticker_candidates
FROM financial_facts
UNION
SELECT company_name, issuer_cik, reference_ticker, reference_ticker_date,
       reference_ticker_candidates
FROM sec_filings
ORDER BY company_name, issuer_cik;

-- B. Microsoft financial metrics
SELECT company_name, reference_ticker, reference_ticker_date, ticker,
       identity_status, issuer_cik, concept, observation_fy, observation_fp,
       period_type, period_start, period_end, value, unit, accession_number
FROM financial_facts
WHERE issuer_cik = '0000789019'
ORDER BY filing_date DESC, concept, period_end DESC, observation_id
LIMIT 20;

-- C. Revenue and net income, preserving the original SEC concepts
SELECT company_name, concept, observation_fy, observation_fp, period_type,
       period_start, period_end, value, unit, accession_number
FROM financial_facts
WHERE issuer_cik = '0000789019'
  AND concept IN ('Revenues', 'RevenueFromContractWithCustomerExcludingAssessedTax',
                  'NetIncomeLoss')
ORDER BY filing_date DESC, concept, period_end DESC, period_start LIMIT 20;

-- D. EPS by actual fiscal period, retaining comparative observations
SELECT concept, observation_fy, observation_fp, period_type, filing_relation,
       period_start, period_end, value, unit, accession_number
FROM financial_facts
WHERE issuer_cik = '0000789019'
  AND concept IN ('EarningsPerShareBasic', 'EarningsPerShareDiluted')
ORDER BY observation_fy DESC, period_end DESC, filing_date DESC, concept LIMIT 20;

-- E. Standalone quarter versus multi-quarter YTD from the same filing
SELECT concept, observation_fy, observation_fp, period_type, filing_relation,
       period_start, period_end, value, unit, accession_number
FROM financial_facts
WHERE issuer_cik = '0000789019' AND accession_number = '0001193125-26-191507'
  AND period_type IN ('quarter', 'ytd') AND concept = 'EarningsPerShareDiluted'
ORDER BY period_end DESC, period_type;

-- F. Microsoft SEC filings
SELECT company_name, reference_ticker, reference_ticker_date, ticker,
       identity_status, issuer_cik, form_type, filing_date, report_date,
       accession_number, primary_document
FROM sec_filings
WHERE issuer_cik = '0000789019'
ORDER BY filing_date DESC, observation_id;

-- G. Preserve facts without an admitted filing parent
SELECT f.company_name, f.concept, f.value, f.unit, f.accession_number,
       s.form_type, s.report_date, s.primary_document
FROM financial_facts AS f
LEFT JOIN sec_filings AS s ON s.observation_id = f.filing_observation_id
WHERE f.issuer_cik = '0000789019'
ORDER BY f.filing_date DESC, f.observation_id LIMIT 20;

-- H. Ambiguous ticker candidates at the reference date
SELECT DISTINCT company_name, issuer_cik, reference_ticker_date,
       reference_ticker_candidates, identity_status
FROM financial_facts
WHERE identity_status = 'multiple_candidate_securities'
ORDER BY issuer_cik;
```
