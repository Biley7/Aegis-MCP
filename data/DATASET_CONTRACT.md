# AEGIS-PROCURE Dataset Contract (Spec 2)

Binding contract between the dataset generator (`data/generate_datasets.py`, tasks 5.x / 6.x),
the four specialists (tasks 11-14), the Validator Service, and `y_gold.json` scoring (Spec 3
ARCHER). Every literal named here (table headers, pset names, key formats, prefixes) is defined
once as a constant in the **SHARED SCENARIO CONSTANTS** section of `generate_datasets.py`.
Generators must import those constants rather than retyping strings. Specialists must parse by
these rules and must not branch on package id, vendor name, or file name.

Spec 1 behaviour this contract depends on (frozen, read-only):

- `ingestion.docling_parser.parse_pdf` sets `doc_id = Path(pdf).stem`. Its pdfplumber path emits
  one `pdf_text` citation per page (whole page text, `page_no` 1-based) and one `pdf_table`
  citation per non-blank cell (`row_idx` set, `bbox` set, **no column index**). Blank cells are
  skipped.
- `ingestion.ifc_bridge` drops IFC units (`BimPropertyValue.unit` is always `None`) and diffs
  properties under the key `"<PsetName>.<PropertyName>"`.
- `solvers.compliance_z3.evaluate_clause`: `==`, `>=`, `<=`, `range` are **numeric only** (a
  string required value gives `MANUAL_CHECK`); `enum_in` compares a string claim against a list
  (case-sensitive); `flag` needs booleans on both sides; `claimed_value=None` gives `ALERT`.
- `solvers.schedule_mc.simulate` semantics, see section F.

### Raw vs derived artifacts (Req 1.12)

`artifact_role()` in the generator classifies every file it writes:

- **Raw generated source records**: `cwicr_rates.sqlite`, `oem_equivalents.json`,
  `vendor_prequal_registry.json`, `CWICR_PROVENANCE.md`, and per package the two IFC
  revisions, the spec and RFI PDFs, `schedule_cpm.json`, and `quotes/*.pdf`. Specialists read
  only these.
- **Derived (oracle) outputs**: `y_gold.json` in each package directory. It holds the benchmark
  labels computed from the scenario constants and section J. Specialists must never read it.

No raw artifact carries a derived label (verdict, price status, plug amount, landed cost, P80,
gate decision). `schedule_cpm.json` `notes` restates fixed `simulate` semantics, and the
registry's `conflicting_evidence` / `conflict_detail` record the disagreeing sources as data;
neither is an analytical result. `y_gold.json` shares the package directory with raw records
but is a separate file.

### Generation, validation, reproducibility

`main()` writes every artifact, then runs `validate_outputs()` once and fails with every
problem listed. `--validate-only` validates an existing directory without writing. All
writers fully overwrite (the SQLite file is built in a temp file and `os.replace`d), so plain
and `--force` reruns are byte-identical for a given environment (see section D for the
IfcOpenShell header caveat). Every JSON artifact has an integer `schema_version` and is
written with `sort_keys=True`, two-space indent, and a trailing newline.

---

## A. Requirement Schedule table (every spec / RFI / addendum PDF)

Each spec-type PDF contains exactly one Requirement Schedule table (it may continue on following
pages, each continuation page repeating the header row). Header row, exactly:

```
Clause ID | Parameter | Operator | Required Value | Unit | Applies To | Section
```

| Column | Rule |
|---|---|
| Clause ID | Stable id unique within the package, e.g. `26-2413-2.3.A` or `RFI-104-R1`. A later-authority clause that overrides an earlier one has a **different** Clause ID and the **same** Parameter. |
| Parameter | snake_case name from the Parameter vocabulary below. |
| Operator | One of Spec 1 `SpecRequirement.operator` literals: `>=`, `<=`, `==`, `range`, `flag`, `enum_in`. `==`/`>=`/`<=`/`range` are numeric only. String-valued parameters (e.g. `busbar_material`) **must** use `enum_in`, never `==`. |
| Required Value | `flag`: `true` or `false`. `enum_in`: allowed values separated by `;` (e.g. `Copper`). `range`: `low..high` (e.g. `450..500`). Numeric operators: a plain number without unit or thousands separator (e.g. `100`, `2000`). |
| Unit | Unit string understood by `compliance_z3.normalize` (`V`, `kV`, `A`, `kA`, `kW`, `Tons`, `GPM`, `L/s`), or `-` for unitless parameters (flag / enum). |
| Applies To | IFC class the requirement is checked against for BIM checks (e.g. `IfcElectricDistributionBoard`, `IfcChiller`), or `-` if the requirement is checked only against vendor declarations. If an IFC class is named, every element of that class in the latest revision is checked; a missing property yields `ALERT` (never zero). |
| Section | Human-readable section reference, e.g. `2.3.A`. Used as `ProvenanceCitation.section`. |

Page 1 header lines (plain text, one per line, before any table):

```
Document ID: <doc_id>                       # MUST equal the PDF filename stem
Authority: BASE_SPEC | ADDENDUM | RFI       # Spec 1 SpecRequirement.authority literal
Issued: YYYY-MM-DDT00:00:00Z                # fixed literal, never the wall clock
```

The authority literal is what `precedence_graph.resolve_precedence` uses, so the RFI's
`Authority: RFI` makes it override the base spec's `Authority: BASE_SPEC` clause for the same
Parameter.

### Parameter vocabulary

| Parameter | Kind | Unit | Notes |
|---|---|---|---|
| `system_voltage` | numeric | `V` | Nominal system voltage (480 V for Package A). |
| `sccr` | numeric | `kA` | Short-circuit current rating of the assembly. |
| `busbar_material` | enum | `-` | `Copper` or `Aluminum` (capitalized, case-sensitive). |
| `dual_feed_ats` | flag | `-` | Dual-feed automatic transfer switch provided. |
| `cooling_capacity` | numeric | `Tons` | Chiller capacity; claims in `kW_th` are converted, see H. |
| `chilled_water_flow` | numeric | `GPM` | Evaporator flow; claims in `L/s` are normalized, see H. |
| `factory_performance_test` | flag | `-` | Witnessed factory performance test (Package B). |
| `glycol_fill` | flag | `-` | Glycol fill included (Package B). |
| `vibration_isolation` | flag | `-` | Spring vibration isolators included (Package B). |

Later tasks may append parameters; each must be added here and as a `PARAM_*` constant.

## B. Bid Form table (owner-defined line items)

The base spec PDF holds the Bid Form. An RFI / addendum that adds scope may hold a **Bid Form
Addition** table with the same header (e.g. Package A item `A-08`, dual-feed ATS, is listed only
on `RFI_104_Addendum.pdf` page 3; `A-01`..`A-07` are on `Spec_Div26_262413.pdf` page 5). The
package Bid Form is the union of every document's Bid Form rows; an Item Code appears in exactly
one document (additions never redefine an existing code). A specialist identifies a Bid Form
table by its header cells, not by document name.

Header row, exactly:

```
Item Code | Description | Unit | Quantity Basis | CWICR Ref
```

| Column | Rule |
|---|---|
| Item Code | Stable id, becomes `QuoteLineItem.line_id`, e.g. `A-01`. |
| Description | Owner's line description. |
| Unit | `EA`, `LS`, `section`, `set`, ... |
| Quantity Basis | An IFC class name (quantity = count of that class's elements in the governing, i.e. latest, BIM revision), a literal number, or `LS`. |
| CWICR Ref | `AEGIS-CWICR-*` id used for plug costing when a vendor excludes, blanks, or TBDs this item; `-` if none. |

For Package A, one `section` (bay) equals one `IfcElectricDistributionBoard` element (stated in
the Bid Form note). The `Qto_AegisSwitchgearQuantities.section_count` quantity is informational
only and is never multiplied into a Bid Form quantity.

### Package A documents (task 5.2)

Single source of truth: `PKG_A_SPEC_REQUIREMENTS`, `PKG_A_RFI_REQUIREMENTS`,
`PKG_A_SPEC_BID_FORM`, `PKG_A_RFI_BID_FORM` (`PKG_A_BID_FORM` = union) in `generate_datasets.py`.

| Doc (`doc_id`) | Authority / Issued | Pages | Tables |
|---|---|---|---|
| `Spec_Div26_262413` | `BASE_SPEC` / `2026-01-15T00:00:00Z` | 5 (p1 Part 1, p2 Part 2, p3 Part 3) | p4 Requirement Schedule, p5 Bid Form |
| `RFI_104_Addendum` | `RFI` / `2026-03-02T00:00:00Z` | 3 (p1 Q/R narrative) | p2 Requirement Schedule, p3 Bid Form Addition |

| Clause ID | Parameter | Operator | Required Value | Unit | Applies To | Section |
|---|---|---|---|---|---|---|
| `26-2413-2.2.A` | `system_voltage` | `==` | `480` | `V` | `IfcElectricDistributionBoard` | `2.2.A` |
| `26-2413-2.2.B` | `sccr` | `>=` | `65` | `kA` | `IfcElectricDistributionBoard` | `2.2.B` |
| `26-2413-2.3.A` | `busbar_material` | `enum_in` | `Copper` | `-` | `IfcElectricDistributionBoard` | `2.3.A` |
| `RFI-104-R1` | `sccr` | `>=` | `100` | `kA` | `IfcElectricDistributionBoard` | `R1` |
| `RFI-104-R2` | `dual_feed_ats` | `flag` | `true` | `-` | `-` | `R2` |

`RFI-104-R1` supersedes `26-2413-2.2.B` (same Parameter, higher authority). RFI Section cells
(`R1`, `R2`) name the numbered Response paragraphs on RFI page 1; the RFI narrative cites the base
spec as `Section 2.2.B (Spec_Div26_262413, page 2)`.

| Item Code | Description | Unit | Quantity Basis | CWICR Ref | Doc |
|---|---|---|---|---|---|
| `A-01` | Low-voltage main switchgear assembly (section/bay) | `section` | `IfcElectricDistributionBoard` | `AEGIS-CWICR-DIV26-005` | spec |
| `A-02` | Busway tap box | `EA` | `1` | `-` | spec |
| `A-03` | Spare fuses (one set per section) | `set` | `IfcElectricDistributionBoard` | `-` | spec |
| `A-04` | Seismic anchoring | `section` | `IfcElectricDistributionBoard` | `AEGIS-CWICR-DIV26-003` | spec |
| `A-05` | Freight to site | `LS` | `LS` | `AEGIS-CWICR-DIV26-001` | spec |
| `A-06` | Crane rigging and setting | `LS` | `LS` | `AEGIS-CWICR-DIV26-002` | spec |
| `A-07` | Factory witness testing (FWT) | `LS` | `LS` | `AEGIS-CWICR-DIV26-004` | spec |
| `A-08` | Dual-feed automatic transfer switch (ATS) | `EA` | `1` | `-` | RFI |

### Package B documents (task 6.2)

Single source of truth: `PKG_B_SPEC_REQUIREMENTS`, `PKG_B_RFI_REQUIREMENTS`,
`PKG_B_SPEC_BID_FORM` (`PKG_B_BID_FORM`; RFI 209 adds no Item Codes) and `PKG_B_DOCUMENTS` in
`generate_datasets.py`. Both packages are rendered and validated by the same generic
`SpecDocument` / `generate_spec_documents` / `validate_spec_documents` layer.

| Doc (`doc_id`) | Authority / Issued | Pages | Tables |
|---|---|---|---|
| `Spec_Div23_236416` | `BASE_SPEC` / `2026-02-10T00:00:00Z` | 5 (p1 Part 1, p2 Part 2, p3 Part 3) | p4 Requirement Schedule, p5 Bid Form |
| `RFI_209_Addendum` | `RFI` / `2026-04-08T00:00:00Z` | 2 (p1 Q/R narrative) | p2 Requirement Schedule |

Section 23 64 16 "Centrifugal Water Chillers": 2,000-ton plant = N=2 duty chillers x 1,000 tons
plus one standby (N+1). Narrative sections: 1.1 summary, 1.3 scope (glycol fill, witnessed
factory performance test, isolators, rigging and setting, startup), 1.4 submittals (unit
conventions of section H), 2.2.A capacity, 2.2.B flow, 2.3.A glycol fill, 2.4.A vibration
isolators, 2.5.A factory performance testing (AHRI 550/590, witnessed), 3.1 rigging and setting
(section pages: `PKG_B_SPEC_SECTION_PAGES`).

| Clause ID | Parameter | Operator | Required Value | Unit | Applies To | Section |
|---|---|---|---|---|---|---|
| `23-6416-2.2.A` | `cooling_capacity` | `>=` | `1000` | `Tons` | `IfcChiller` | `2.2.A` |
| `23-6416-2.2.B` | `chilled_water_flow` | `>=` | `2200` | `GPM` | `IfcChiller` | `2.2.B` |
| `23-6416-2.5.A` | `factory_performance_test` | `flag` | `true` | `-` | `-` | `2.5.A` |
| `23-6416-2.3.A` | `glycol_fill` | `flag` | `true` | `-` | `-` | `2.3.A` |
| `23-6416-2.4.A` | `vibration_isolation` | `flag` | `true` | `-` | `-` | `2.4.A` |
| `RFI-209-R1` | `chilled_water_flow` | `>=` | `2400` | `GPM` | `IfcChiller` | `R1` |

`RFI-209-R1` supersedes `23-6416-2.2.B` (same Parameter, higher authority). RFI page 1 cites
the base spec as `Section 2.2.B (Spec_Div23_236416, page 2)` (R1) and `Section 1.1
(Spec_Div23_236416, page 1)` (Q2). Response R2 is narrative only (no schedule row): the standby
chiller is in scope, every `IfcChiller` in the latest revision (`titan_revB`, so CH-1/CH-2/CH-3)
must meet every requirement, and `IfcChiller` Quantity Basis counts come from that revision.
Generator invariant (`_check_package_b_requirement_design`): every Rev B chiller value meets the
governing minimum after Spec 1 conversion (CH-2 3516.8 kW_th = 1000.0 Tons; 151.42 L/s >= 2400
GPM = 151.41648 L/s), so the only planted capacity finding is CH-3's missing pset (ALERT).

| Item Code | Description | Unit | Quantity Basis | CWICR Ref |
|---|---|---|---|---|
| `B-01` | Centrifugal water chiller, 1,000-ton nominal | `EA` | `IfcChiller` | `-` |
| `B-02` | Chilled-water loop glycol fill | `LS` | `LS` | `AEGIS-CWICR-DIV23-001` |
| `B-03` | Factory performance testing (witnessed) | `LS` | `LS` | `AEGIS-CWICR-DIV23-002` |
| `B-04` | Spring vibration isolators (set per chiller) | `set` | `IfcChiller` | `AEGIS-CWICR-DIV23-003` |
| `B-05` | Rigging and setting | `LS` | `LS` | `AEGIS-CWICR-DIV23-004` |
| `B-06` | Startup and commissioning | `LS` | `LS` | `-` |

The Bid Form note states one chiller (EA) and one isolator set each correspond to one
`IfcChiller` element, standby counted (Rev B count = 3).

## C. Vendor quote PDFs

Page 1 cover lines (plain text, one per line):

```
Vendor ID: VEND-...
Vendor Name: ...
Package: <package_id>
Quote Ref: ...
Lead Time: <low>-<high> weeks ARO (most likely <mode>)
```

Itemized table header row, exactly:

```
Item Code | Description | Qty | Unit | Unit Price | Extended | Note
```

Price cell literal forms (Unit Price / Extended):

| Form | Meaning (classified by Spec 1 `classify_price_status`) |
|---|---|
| `$12,345.00` | Priced. |
| `$0.00 (Included)` | Included at zero. |
| *(blank)* | Missing price. Because blank cells emit no citation, a blank is detected as "no citation inside that column's x-range for that row". |
| `TBD / per site walk` | Ambiguous / TBD. |
| `Excluded - see Note 7` | Footnote-excluded. |

- **Note** column holds the footnote number (e.g. `7`) or is blank.
- A Footnotes section on a later page, one line per note: `Note 7: <text naming excluded Item Codes>`.
- A Technical Compliance Declaration table, header exactly `Parameter | Declared Value | Unit`
  (Parameter from the vocabulary in A; Unit `-` for flag/enum; flags `true`/`false`).
- A plain-text line `Quote Total: $1,380,000.00`.
- Package A quotes are at least 4 pages.

PDF layout rules (because table citations carry `row_idx` but no column index, and blank cells
are skipped):

1. At most **one table per page**.
2. Fixed column widths per table type, and the header row is always present (repeated on
   continuation pages), so a specialist recovers each cell's column from the header cells'
   bbox x-ranges.
3. Every table is drawn with a full grid (`TableStyle` `GRID`) so pdfplumber detects it.
4. Text only (ReportLab `Paragraph`/`Table`), never rasterized text.

### Quote page layout (generic quote layer, every package)

Generic layer in `generate_datasets.py`: `QuoteLine`, `QuoteDeclaration`, `QuoteFootnote`,
`VendorQuote`, `bid_form_quote_line`, `generate_vendor_quote(path, quote, subject=...)`,
`validate_vendor_quote(path, quote)`, `quote_cell_to_raw_vendor_cell`. Package B (task 6.3) reuses
it unchanged. Quote PDFs live in `<package_dir>/quotes/`; `doc_id` = filename stem.

| Page | Content |
|---|---|
| 1 | Plain-text lines `Vendor ID:`, `Vendor Name:`, `Package:`, `Quote Ref:`, `Lead Time:`, `Quote Date:` (fixed literal), `Validity: <n> days from quote date`; title; one-line synthetic disclosure (`QUOTE_SYNTHETIC_DISCLOSURE`); basis paragraph(s) naming the spec / RFI doc_ids and the BIM revision the quantities came from. |
| 2 | Itemized Quote table, then the plain-text line `Quote Total: $X` (not a table cell). |
| 3 | Technical Compliance Declaration table (`Parameter | Declared Value | Unit`). |
| 4 | Text only: Scope Inclusions, Scope Exclusions, Commercial Footnotes (`Note N: ...`, one line each, naming excluded Item Codes explicitly). |

- Itemized Quote column widths (`QUOTE_ITEM_COL_WIDTHS` 60/270/40/60/130/110/50): Item Code,
  Description, Qty, Unit, Unit Price, Extended, Note. Declaration widths 240/240/240.
- Rows are in Bid Form order, one per Bid Form Item Code; Description / Unit are copied from the
  Bid Form; Qty is a plain number (`3`, `1`).
- Extended is printed only for priced lines (`Qty x Unit Price`) and for `$0.00 (Included)`
  lines (same literal); it is blank for blank, excluded, and TBD lines.
- `Quote Total` = sum of priced Extended amounts. It may carry a suffix, e.g.
  `Quote Total: $1,310,000.00 (excludes items priced TBD)`; parse the amount after the prefix.

### Mapping an extracted Unit Price cell to Spec 1 `RawVendorCell`

Spec 1 `classify_price_status` must not see the raw printed literal for every form (for example
`RawVendorCell(value_text="$0.00 (Included)")` classifies as `AMBIGUOUS_TBD`, because
`_parse_amount` cannot parse it). Specialists map the Unit Price cell (column recovered from the
header bbox x-range) as below; the generator applies the same reference mapping
(`quote_cell_to_raw_vendor_cell`) to the re-parsed PDFs and checks every line against the
unmodified Spec 1 function:

| Printed Unit Price cell | `RawVendorCell` | `classify_price_status` |
|---|---|---|
| `$455,000.00` | `value_text="$455,000.00"` | `PRICED` |
| `$0.00 (Included)` | `value_text="0.00", explicit_zero_included=True` | `INCLUDED_ZERO` |
| *(no citation in the column for that row)* | `value_text=None` | `BLANK_MISSING` |
| `Excluded - see Note 7` | `value_text=<cell>, footnote_text=<text of "Note 7:" line on page 4>` | `FOOTNOTE_EXCLUDED` |
| `TBD / per site walk` | `value_text=<cell>` | `AMBIGUOUS_TBD` |

`_AMBIGUOUS_PHRASES` (`tbd`, `per site walk`) matches only the whole string, so
`TBD / per site walk` reaches `AMBIGUOUS_TBD` through the unparseable-amount branch; the result is
the same. If the referenced footnote is missing, leave `footnote_text=None`: the cell then
classifies as `AMBIGUOUS_TBD` (never as a price).

### Package A quotes (task 5.4)

Single source of truth: `PKG_A_QUOTES` (built from `PKG_A_BID_FORM`, `PKG_A_VENDOR_LEAD_TIMES`,
`PKG_A_QUOTE_TOTALS_USD`, `PKG_A_QUOTE_FILENAMES`, `PKG_A_QUOTE_REFS`) in
`generate_datasets.py`. `PKG_A_EXPECTED_PRICE_STATUS` records the expected Spec 1 status per
`(vendor_id, line_id)` for y_gold (task 5.5); specialists never read it. Quote Date `2026-03-16`,
validity 90 days. Vendor Name = registry `vendor_name` (e.g. `Apex Power Systems (synthetic)`).

| File (`doc_id`) | Vendor ID | Quote Ref | Lead (low-high, mode) | Qty basis | Quote Total |
|---|---|---|---|---|---|
| `Apex_Power_Systems` | `VEND-APEX-001` | `APX-HYP-26-0316` | 34-40, 37 | `hyperion_revB` (3 sections) | `$1,380,000.00` |
| `VoltCore_Industrial` | `VEND-VOLTCORE-002` | `VCI-HYP-26-0316` | 30-36, 33 | `hyperion_revA` (2 sections) | `$1,140,000.00` |
| `Meridian_Electrical` | `VEND-MERIDIAN-003` | `MER-HYP-26-0316` | 48-56, 52 | `hyperion_revB` (3 sections) | `$1,295,000.00` |
| `Nexus_Switchgear` | `VEND-NEXUS-004` | `NXS-HYP-26-0316` | 36-42, 39 | `hyperion_revB` (3 sections) | `$1,310,000.00 (excludes items priced TBD)` |

Unit Price per line (Qty in parentheses):

| Item | Apex | VoltCore | Meridian | Nexus |
|---|---|---|---|---|
| `A-01` | (3) `$380,000.00` | (2) `$455,000.00` | (3) `$350,000.00` | (3) `$365,000.00` |
| `A-02` | (1) `$28,000.00` | (1) `$24,000.00` | (1) `$26,000.00` | (1) `TBD / per site walk` |
| `A-03` | (3) `$4,000.00` | (2) `$0.00 (Included)` | (3) `$3,500.00` | (3) `$3,800.00` |
| `A-04` | (3) `$3,000.00` | (2) *blank* | (3) `$2,800.00` | (3) `$3,100.00` |
| `A-05` | (1) `$18,000.00` | (1) `Excluded - see Note 7` | (1) `$17,000.00` | (1) `$18,000.00` |
| `A-06` | (1) `$25,000.00` | (1) `Excluded - see Note 7` | (1) `$23,000.00` | (1) `$24,500.00` |
| `A-07` | (1) `$16,000.00` | (1) `Excluded - see Note 7` | (1) `$14,100.00` | (1) `$15,800.00` |
| `A-08` | (1) `$132,000.00` | (1) `$206,000.00` | (1) `$146,000.00` | (1) `$136,000.00` |

Expected statuses: Apex and Meridian all `PRICED`; VoltCore `A-03` `INCLUDED_ZERO`, `A-04`
`BLANK_MISSING`, `A-05`/`A-06`/`A-07` `FOOTNOTE_EXCLUDED`, others `PRICED`; Nexus `A-02`
`AMBIGUOUS_TBD`, others `PRICED`.

Technical Compliance Declarations (`system_voltage` V, `sccr` kA, `busbar_material` -,
`dual_feed_ats` -): Apex, Meridian, Nexus `480` / `100` / `Copper` / `true`; VoltCore `480` /
`65` / `Aluminum` / `true` (fails `RFI-104-R1` and `26-2413-2.3.A`).

VoltCore page 4 footnote, exactly: `Note 7: Items A-05, A-06 and A-07 (freight, crane rigging,
factory witness testing) are excluded from this proposal.` Apex, Meridian, and Nexus have no
footnotes. VoltCore's page 4 does not mention the blank `A-04` line (the trap is detectable only
from the table). Nexus's page 4 states that `A-02` will be priced after a site walk.

### Package B quotes (task 6.3)

Single source of truth: `PKG_B_QUOTES` (built from `PKG_B_BID_FORM`, `PKG_B_VENDOR_LEAD_TIMES`,
`PKG_B_QUOTE_TOTALS_USD`, `PKG_B_QUOTE_FILENAMES`, `PKG_B_QUOTE_REFS`) in
`generate_datasets.py`, rendered and validated by the same generic quote layer as Package A.
Quantity checks follow each Bid Form row's Quantity Basis (`IfcChiller` = 2 in `titan_revA`,
3 in `titan_revB`; `LS` = 1). `PKG_B_EXPECTED_PRICE_STATUS` records the expected Spec 1 status
per `(vendor_id, line_id)` for y_gold (task 6.4); specialists never read it. Quote Date
`2026-04-20` (after RFI 209), validity 90 days. Vendor Name = registry `vendor_name`.

| File (`doc_id`) | Vendor ID | Quote Ref | Lead (low-high, mode) | Qty basis | Quote Total |
|---|---|---|---|---|---|
| `Glacier_Thermal_Systems` | `VEND-GLACIER-101` | `GTS-TTN-26-0420` | 34-42, 38 | `titan_revB` (3 chillers) | `$1,982,000.00` |
| `Boreal_Mechanical` | `VEND-BOREAL-102` | `BMC-TTN-26-0420` | 38-46, 42 | `titan_revA` (2 chillers) | `$1,325,000.00` |
| `Cascade_Chiller_Works` | `VEND-CASCADE-103` | `CCW-TTN-26-0420` | 44-58, 50 | `titan_revB` (3 chillers) | `$1,908,000.00` |

Unit Price per line (Qty in parentheses):

| Item | Glacier | Boreal | Cascade |
|---|---|---|---|
| `B-01` | (3) `$620,000.00` | (2) `$640,000.00` | (3) `$598,000.00` |
| `B-02` | (1) `Excluded - see Note 3` | (1) `$21,000.00` | (1) `$20,000.00` |
| `B-03` | (1) `$30,000.00` | (1) `Excluded - see Note 5` | (1) `$32,000.00` |
| `B-04` | (3) `$9,000.00` | (2) *blank* | (3) `$0.00 (Included)` |
| `B-05` | (1) `$40,000.00` | (1) `Excluded - see Note 5` | (1) `$39,000.00` |
| `B-06` | (1) `$25,000.00` | (1) `$24,000.00` | (1) `$23,000.00` |

Expected statuses: Glacier `B-02` `FOOTNOTE_EXCLUDED`, others `PRICED`; Boreal `B-03`/`B-05`
`FOOTNOTE_EXCLUDED`, `B-04` `BLANK_MISSING`, others `PRICED`; Cascade `B-04` `INCLUDED_ZERO`,
others `PRICED`.

Technical Compliance Declarations (`cooling_capacity`, `chilled_water_flow`,
`factory_performance_test`, `glycol_fill`, `vibration_isolation`; every flag declared `true` by
every vendor):

| Vendor | `cooling_capacity` | `chilled_water_flow` | Planted trap |
|---|---|---|---|
| Glacier | `1000` `Tons` | `2400` `GPM` | Hidden exclusion: declares `glycol_fill` `true` while Note 3 excludes `B-02`. |
| Boreal | `3516.8` `kW_th` | `151.42` `L/s` | Unit challenge (section H): `convert_quantity(3516.8, "kW_th", "Tons")` = 1000.0000000000001 >= 1000; `normalize(151.42, "L/s")` = 151.42 L/s >= `normalize(2400, "GPM")` = 151.41648 L/s, so both pass. Revision trap: Rev A quantities. Hidden exclusions: declares `factory_performance_test` `true` while Note 5 excludes `B-03`; isolators `B-04` blank. |
| Cascade | `1000` `Tons` | `2300` `GPM` | Precedence trap: passes base `23-6416-2.2.B` (>= 2200) but fails governing `RFI-209-R1` (>= 2400). |

Page 4 footnotes, exactly:

- Glacier: `Note 3: Item B-02 (chilled-water loop glycol fill) is excluded from this proposal;
  glycol supply and fill by others.` (one line in the PDF)
- Boreal: `Note 5: Items B-03 and B-05 (factory performance testing, rigging and setting) are
  excluded from this proposal.` (one line in the PDF)
- Cascade: no footnotes; page 4 states the isolators are included at no charge.

Boreal's page 4 does not mention the blank `B-04` line (detectable only from the table).

## D. IFC property convention

- Requirement-bearing properties live in psets whose **property name equals the Parameter**.
- Because Spec 1 drops IFC units, each numeric property has a sibling string property
  `<parameter>_unit` in the same pset holding the unit (e.g. `sccr` = `65.0`, `sccr_unit` = `kA`).
- Pset names:
  - Electrical boards: `Pset_AegisElectricalRatings` (`system_voltage`, `sccr`, `busbar_material`).
  - Chillers: `Pset_AegisChillerPerformance` (e.g. `chilled_water_flow`) and capacity in a
    separate `Pset_AegisChillerCapacity` (`cooling_capacity`, `cooling_capacity_unit`), so the
    Package B trap can omit the whole capacity pset from one chiller.
- Quantity sets (not requirement-bearing) use `Qto_Aegis*` names, e.g.
  `Qto_AegisSwitchgearQuantities.section_count` (`IfcQuantityCount`). They are informational and
  never a bid Quantity Basis.
- Element Names are stable across revisions (e.g. `SWGR-MSB-1`).
- GUIDs: `ifcopenshell.guid.compress(uuid.uuid5(IFC_GUID_NAMESPACE, key).hex)` with
  `key = f"{package_id}:{ifc_class}:{Name}"` for spatial elements and products. Persisting
  elements keep their GUID across revisions; a new element gets a new GUID. Psets and
  relationships also get GUIDs derived from stable semantic keys.
- IFC SET aggregates that IfcOpenShell API helpers may fill from a Python set are sorted before
  writing: `RelatedElements` / `RelatedObjects` by GlobalId, `IfcUnitAssignment.Units` by
  (UnitType, Prefix, Name), `IfcPropertySet.HasProperties` and `IfcElementQuantity.Quantities`
  by Name. Together with stable GUIDs this makes reruns byte-identical, including repeated runs
  inside one Python process.
- IFC header `FILE_NAME` time stamp is the fixed literal `IFC_HEADER_TIMESTAMP`; the file name
  field is the IFC filename; originating system is `AEGIS-PROCURE generate_datasets.py`. The
  preprocessor-version field stays the installed IfcOpenShell version string, so byte identity
  holds for a given environment (logical identity holds across versions).
- IFC-sourced citations use `source_type="ifc_bim"`, `doc_id` = IFC filename stem (e.g.
  `hyperion_revB`), and `ifc_guid` set.
- **Revision order.** A package's IFC revisions are the `*.ifc` files in the package directory
  sorted by file stem; the last one is the latest (governing) revision and the one before it is
  the previous revision for diffing (`hyperion_revA` < `hyperion_revB`, `titan_revA` <
  `titan_revB`). Revision file stems must therefore sort in issue order. Implemented once in
  `specialists/package_evidence.discover_package` (`PackageManifest.latest_ifc_revision`).

### Package A BIM (task 5.1)

Spatial tree, identical in both revisions: `IfcProject "Project Hyperion"` > `IfcSite
"Hyperion Site"` > `IfcBuilding "Hyperion Data Hall 1"` > `IfcBuildingStorey "Level 2"` >
`IfcSpace "Electrical Room 2A"` and `IfcSpace "Electrical Room 2B"`.

| Board | Rev A | Rev B | Room (direct container) |
|---|---|---|---|
| `SWGR-MSB-1` | present, sccr 65 kA | same GUID, sccr 100 kA | Electrical Room 2A |
| `SWGR-MSB-2` | present, sccr 65 kA | same GUID, sccr 100 kA | Electrical Room 2A |
| `SWGR-MSB-3` | absent | new GUID, sccr 100 kA | Electrical Room 2B |

All boards: `system_voltage` 480 V, `busbar_material` `Copper`, `section_count` 5. Both rooms
exist in both revisions, so `diff_revisions(revA, revB)` reports exactly: `SWGR-MSB-3` ADDED,
`SWGR-MSB-1`/`SWGR-MSB-2` PROPERTY_MODIFIED with `Pset_AegisElectricalRatings.sccr` 65.0 -> 100.0.
The boards carry no `dual_feed_ats` property, so an RFI clause on `dual_feed_ats` should use
`Applies To` `-` (vendor declaration check) unless a BIM ALERT is intended.

### Package B BIM (task 6.1)

Single source of truth: `PKG_B_*` IFC constants, `PKG_B_REV_A_CHILLERS`, `PKG_B_REV_B_CHILLERS`
in `generate_datasets.py`. Files `titan_revA.ifc` / `titan_revB.ifc` (`doc_id` `titan_revA` /
`titan_revB`), IFC4, built with the same helpers as Package A (`_new_ifc4_model`,
`_assign_stable_guids`, `_write_ifc_deterministic`).

Spatial tree, identical in both revisions: `IfcProject "Project Titan"` > `IfcSite "Titan Site"`
> `IfcBuilding "Titan Central Utility Plant"` > `IfcBuildingStorey "Level 1"` > `IfcSpace
"Chiller Hall CH-1"` (GUID `2rQjcEy01KAwjdPVzITJoK`). Every chiller is directly contained in
Chiller Hall CH-1.

Plant design: 2,000 tons = N=2 duty chillers x 1,000 tons (Rev A). Rev B adds standby `CH-3`
(N+1), so the `IfcChiller` count goes 2 -> 3.

| Chiller | GUID | Rev A | Rev B | `Pset_AegisChillerCapacity` | `Pset_AegisChillerPerformance` |
|---|---|---|---|---|---|
| `CH-1` | `2h3te5_n5S1PVPsLavlH8L` | present | same GUID, same values | `cooling_capacity` 1000.0, `_unit` `Tons` | `chilled_water_flow` 2400.0, `_unit` `GPM` |
| `CH-2` | `24iNCLh2XRoOLnCl_iRd1x` | present | same GUID, same values | `cooling_capacity` 3516.8, `_unit` `kW_th` | `chilled_water_flow` 151.42, `_unit` `L/s` |
| `CH-3` | `1U71FRTAPHGPV0j8ZbysPy` | absent | new GUID | **pset absent** (planted trap) | `chilled_water_flow` 2400.0, `_unit` `GPM` |

- Every chiller has `Qto_AegisChillerQuantities.unit_count` = 1 (`IfcQuantityCount`,
  informational, never multiplied into a Bid Form quantity).
- Planted trap: `CH-3` has no `Pset_AegisChillerCapacity` at all (no zero, no placeholder), so
  its Spec 1 snapshot `property_sets` is exactly `{"Pset_AegisChillerPerformance": [...]}`. A
  `cooling_capacity` clause with `Applies To` `IfcChiller` must yield `ALERT` for
  `1U71FRTAPHGPV0j8ZbysPy` and cite that GUID (Req 6.3, 6.4).
- `CH-2` is the same machine as `CH-1` in other units (unit challenge, see H).
- `diff_revisions(titan_revA, titan_revB)` reports exactly one delta: `CH-3` ADDED
  (`new_ifc_class` `IfcChiller`). `CH-1` / `CH-2` produce no delta.

## E. Canonical keys (y_gold and reports MUST match exactly)

| Domain | Key |
|---|---|
| Compliance | `ClauseAuditResult.requirement_id = f"{subject_id}::{clause_id}"`; `subject_id` = vendor_id (vendor declaration checks) or ifc_guid (BIM element checks on the latest revision); `clause_id` = winning Clause ID after precedence resolution. Helper: `clause_result_key()`. |
| Bid lines | `(vendor_id, line_id)`, `line_id` = Item Code. |
| Schedule | `LeadTimeForecast.node_id = f"{vendor_id}::{cpm_node_id}"`. Helper: `forecast_node_key()`. |
| Prequal | `vendor_id`. |
| BIM diffs | `ifc_guid`. |
| CWICR adjustments | `(vendor_id, line_id) -> cwicr_id`. |

## F. Schedule (`schedule_cpm.json`)

`schedule_mc.simulate` semantics: node completion = max(own sample, max(dependency
completions)); all values are **absolute week numbers from award (week 0)**;
`slip_days = (P80 - node.supplier_lead_time_weeks_p50) * 7`; `LD = max(0, slip_days) * ld_per_day`.
A node without a distribution completes deterministically at its `supplier_lead_time_weeks_p50`.

```json
{
  "schema_version": 1,
  "package_id": "...",
  "award_week": 0,
  "ld_per_day_usd": 75000,
  "ld_milestone_node_id": "M-14",
  "vendor_lead_time_node_id": "...",
  "vendor_lead_time_equipment_category": "...",
  "ofci_node_ids": ["..."],
  "nodes": [{"node_id": "", "description": "", "depends_on": [], "is_critical_path": true,
             "supplier_lead_time_weeks_p50": 0}],
  "distributions": [{"node_id": "", "kind": "triangular", "low_weeks": 0, "mode_weeks": 0,
                     "high_weeks": 0, "risk_driver": ""}],
  "milestones": {"...": "metadata"}
}
```

- `nodes` entries contain exactly the `BomScheduleNode` fields; `distributions` entries exactly
  the `RiskDistribution` fields.
- The `vendor_lead_time_node_id` node has **no** distribution in the file. At runtime the
  specialist builds it per vendor from that vendor's quote cover `Lead Time:` line
  (low/mode/high taken literally, no arithmetic), with `kind` =
  `vendor_lead_time_distribution_kind` and `risk_driver` = `vendor_lead_time_risk_driver`
  (both top-level fields). Generator helper: `vendor_lead_time_distribution()`.
- Additional top-level fields: `schema_version` (= `SCHEDULE_SCHEMA_VERSION`, `1`), `notes`
  (list of strings restating these semantics),
  `vendor_lead_time_distribution_kind`, `vendor_lead_time_risk_driver`, and
  `vendor_lead_time_equipment_category` (the OEM-catalog `category` of the equipment the vendor
  node delivers; the §J8 OEM-equivalent search keys on this field, never on the package name —
  Package A `lv_switchgear`, Package B `centrifugal_chiller`). The exact top-level key set is
  `SCHEDULE_TOP_LEVEL_FIELDS`.
- Week values are absolute week numbers, **not durations**: durations never add along
  `depends_on` edges. A milestone's `supplier_lead_time_weeks_p50` is its target week.
- `simulate` computes `ld_exposure_usd` for every node; only the `ld_milestone_node_id` forecast
  is contractual LD exposure.
- Node order is significant: `simulate` draws samples in node input order, and the vendor node
  is listed after every OFCI node, so OFCI samples (and every node not downstream of the vendor
  node) are identical across vendors.
- `is_critical_path` marks the zero-float path to the LD milestone.

### Package A schedule (task 5.3)

Single source of truth: `PKG_A_SCHEDULE_NODES`, `PKG_A_SCHEDULE_DISTRIBUTIONS`,
`PKG_A_SCHEDULE_MILESTONES`, `PKG_A_VENDOR_LEAD_TIMES` in `generate_datasets.py`.
`ld_per_day_usd` = 75000, `ld_milestone_node_id` = `M-14`, `vendor_lead_time_node_id` =
`SWGR-DELIVERY`, `ofci_node_ids` = `[OFCI-XFMR, OFCI-UPS]`.

| Node (file order) | Depends on | Critical | p50 / target (wk) | Distribution (triangular, wk) | Risk driver |
|---|---|---|---|---|---|
| `OFCI-XFMR` | - | yes | 36 | 32 / 36 / 44 | `Utility transformer allocation backlog` |
| `OFCI-UPS` | - | no | 44 | 40 / 44 / 52 | `UPS battery module supply constraint` |
| `SWGR-DELIVERY` | - | yes | 42 (need-by) | per vendor, from quote cover | `Vendor quoted lead time` |
| `M-14` | `SWGR-DELIVERY`, `OFCI-XFMR` | yes | 42 | none | - |
| `M-16` | `OFCI-UPS` | no | 50 | none | - |

Milestones: `M-14` "M-14 Energization", target week 42, float 0, LD applies; `M-16` "M-16 UPS
Commissioning", target week 50, LD does not apply. `M-16` is not downstream of the vendor node,
so a switchgear delay never reaches it (localized propagation, Req 11.3).

Quote-cover lead times (`PKG_A_VENDOR_LEAD_TIMES`, weeks ARO, low / mode / high): Apex
`VEND-APEX-001` 34 / 37 / 40, VoltCore `VEND-VOLTCORE-002` 30 / 33 / 36, Meridian
`VEND-MERIDIAN-003` 48 / 52 / 56, Nexus `VEND-NEXUS-004` 36 / 39 / 42.

Spec 1 `simulate` results (seed 42, 5000 trials; informational, y_gold in task 5.5 recomputes
them with the same solver): `M-14` P80 = 42.00 (LD $0) for Apex, VoltCore, and Nexus; Meridian
`M-14` P50 / P80 / P95 = 52.02 / 53.43 / 54.71, LD exposure about $6.0M. `M-16` P80 = 50.00 for
every vendor (identical forecast).

### Package B schedule (task 6.2)

Single source of truth: `PKG_B_SCHEDULE_NODES`, `PKG_B_SCHEDULE_DISTRIBUTIONS`,
`PKG_B_SCHEDULE_MILESTONES`, `PKG_B_VENDOR_LEAD_TIMES` (scenario `PKG_B_SCHEDULE`) in
`generate_datasets.py`; written and validated by the same generic `build_schedule` /
`generate_schedule` / `run_schedule` / `validate_schedule` helpers as Package A.
`ld_per_day_usd` = 40000, `ld_milestone_node_id` = `M-22`, `vendor_lead_time_node_id` =
`CH-DELIVERY`, `ofci_node_ids` = `[OFCI-CT, OFCI-BAS]`.

| Node (file order) | Depends on | Critical | p50 / target (wk) | Distribution (triangular, wk) | Risk driver |
|---|---|---|---|---|---|
| `OFCI-CT` | - | yes | 40 | 36 / 40 / 46 | `Cooling tower fabrication backlog` |
| `OFCI-BAS` | - | no | 46 | 42 / 46 / 54 | `BAS controller semiconductor allocation` |
| `CH-DELIVERY` | - | yes | 44 (need-by) | per vendor, from quote cover | `Vendor quoted lead time` |
| `M-22` | `CH-DELIVERY`, `OFCI-CT` | yes | 44 | none | - |
| `M-24` | `OFCI-BAS` | no | 52 | none | - |

Milestones: `M-22` "M-22 Chilled Water Plant Ready", target week 44, float 0, LD applies;
`M-24` "M-24 BAS Network Commissioning", target week 52, LD does not apply. `M-24` is not
downstream of `CH-DELIVERY` (localized propagation, Req 11.3). `OFCI-CT` P80 = 42.52 < 44.

Quote-cover lead times (`PKG_B_VENDOR_LEAD_TIMES`, weeks ARO, low / mode / high): Glacier
`VEND-GLACIER-101` 34 / 38 / 42, Boreal `VEND-BOREAL-102` 38 / 42 / 46, Cascade
`VEND-CASCADE-103` 44 / 50 / 58.

Spec 1 `simulate` results (informational; y_gold in task 6.4 recomputes them with the same
solver), `M-22` P50 / P80 / P95 and LD: Glacier 44.00 / 44.00 / 44.25, $0; Boreal 44.00 / 44.00 /
44.96, $0; Cascade 50.56 / 53.20 / 55.59, about $2.57M. `M-24` P80 = 52.00 for every vendor.

## G. Vendor IDs

The `VENDOR_*` constants in `generate_datasets.py`. Specialists read `vendor_id` from the quote
cover `Vendor ID:` line, never from vendor names or file names. No package- or vendor-name
branching in specialists.

## H. Units

- `Tons` <-> `kW_th`: Spec 1 `bid_accounting.convert_quantity` (factor 3.5168).
- `GPM` <-> `L/s`: Spec 1 `compliance_z3.normalize` (factor 0.0630902).
- `compliance_z3` has no `kW_th` unit, so a specialist converts a `kW_th` claim to the
  requirement unit with `convert_quantity` before `evaluate_clause`, and preserves the original
  value and unit in the rationale / citation quote.
- Conventions: 1 refrigeration ton = 3.5168 kW_th (12,000 Btu/h); 1 US GPM = 0.0630902 L/s.
  Unit strings are stored literally as `Tons`, `kW_th`, `GPM`, `L/s` (`UNIT_*` constants).
- Package B literal stored values (`PKG_B_CH1_*`, `PKG_B_CH2_*`):
  - `CH-1`: `cooling_capacity` 1000.0 `Tons`; `chilled_water_flow` 2400.0 `GPM`.
  - `CH-2`: `cooling_capacity` 3516.8 `kW_th` (= 1000 x 3.5168; `convert_quantity(3516.8,
    "kW_th", "Tons")` = 1000.0000000000001); `chilled_water_flow` 151.42 `L/s` (2400 x
    0.0630902 = 151.41648, stored rounded to 151.42, which is 2400.0558 GPM).
  - `normalize(2400.0, "GPM")` = (151.41648, `flow`); `normalize(151.42, "L/s")` = (151.42,
    `flow`). The generator checks both CH-2 values against CH-1 with relative tolerance 1e-4.
  - Requirements on these parameters should be `>=` (not `==`), so the rounding never flips a
    verdict.

## I. PDF rendering and extraction layout (all generated PDFs)

Rendered by the shared helpers in `generate_datasets.py` (`render_pdf`, `pdf_table`,
`requirement_schedule_table`, `bid_form_table`) and checked by `validate_pdf_artifact` /
`validate_pdf_table`, which re-parse every PDF with Spec 1's unmodified
`parse_pdf(path, airgap_strict=True)`.

- Page: landscape letter (792 x 612 pt), 0.5 in margins, so tables start at x = 36 pt (pdfplumber
  reports x0 = 42 for the first column; usable width 720 pt). Fonts: standard Helvetica /
  Helvetica-Bold (header row), table text 9 pt.
- ReportLab `invariant=1` plus fixed title / author / subject / creator / keywords metadata, so
  reruns are byte-identical.
- Every table cell is single-line text that fits its column (the generator raises otherwise), so
  each non-blank cell is exactly one `pdf_table` citation whose `quote` is the cell text.
- `row_idx` 0 is the header row on every page that holds the table; data rows are 1..n in table
  order. On a continuation page the repeated header is again `row_idx` 0.
- A table cell citation's `bbox` is the **full grid cell** `(x0, top, x1, bottom)`, not the text
  extent. Every cell in a column has the same `x0`/`x1` as its header cell, so column recovery is:
  the column whose header x-range contains the cell bbox x-center.
- Fixed column x-ranges (pdfplumber coordinates, pt):
  - Requirement Schedule (`REQUIREMENT_SCHEDULE_COL_WIDTHS` 100/140/60/110/50/160/100):
    Clause ID 42-142, Parameter 142-282, Operator 282-342, Required Value 342-452, Unit 452-502,
    Applies To 502-662, Section 662-762.
  - Bid Form (`BID_FORM_COL_WIDTHS` 70/300/60/160/130): Item Code 42-112, Description 112-412,
    Unit 412-472, Quantity Basis 472-632, CWICR Ref 632-762.
  Specialists must derive ranges from the header cells at runtime rather than hard-coding these.
- Every page has text, so `parse_pdf` emits exactly one `pdf_text` citation per page; page 1's
  text lines begin with the `Document ID:` / `Authority:` / `Issued:` lines (spec-type PDFs).
- No drawn lines other than table grids appear on a page (pdfplumber's lines strategy would
  otherwise detect extra tables).

## J. Normative evaluation rules

These rules are **binding**. The benchmark labels in every `y_gold.json` are derived from them,
and downstream consumers (the Spec 2 specialists, the Spec 2 validator / H-CAIL, and the Spec 3
ARCHER orchestrator) MUST follow them so that specialist output can be scored against `y_gold`.
"Spec 1 solver functions" means the frozen `aegis_procure` solver / ingestion functions; all
arithmetic goes through them so labels and runtime share one implementation. A verdict value is
`PASS`, `FAIL`, `ALERT`, or `MANUAL_CHECK`.

### J1. Compliance

The governing requirement for a parameter is `resolve_precedence` over **all** Requirement
Schedule rows for that parameter (spec rows and RFI / addendum rows together). For each governing
requirement:

- **(a) Vendor declaration checks.** For every vendor × governing requirement, emit one check with
  `requirement_id = f"{vendor_id}::{clause_id}"`. The claim is the vendor's declared value and unit
  for that parameter. A missing declaration is `None` (not `0`) and yields `ALERT`.
- **(b) BIM element checks.** For every element of the requirement's Applies-To IFC class in the
  **latest** revision, emit one check with `requirement_id = f"{ifc_guid}::{clause_id}"`. The claim
  is the pset property whose name equals the parameter (its unit comes from the
  `<parameter>_unit` companion property). A missing pset or property is `None` (never `0`) and
  yields `ALERT`. An Applies-To of `-` produces no BIM checks.

Before `evaluate_clause`, convert `kW_th` claims to `Tons` via `convert_quantity` (the original
value/unit is preserved in the rationale). A declared `true` / `false` becomes a bool; any other
text for a boolean parameter stays a string and yields `MANUAL_CHECK`.

### J2. Bid line price status

Each bid line's status is Spec 1 `classify_price_status` applied to the §C `RawVendorCell`
produced from the printed Unit Price cell.

### J3. Required quantity

Resolve the Bid Form Quantity Basis: an IFC class → the count of that class in the latest
revision; a number → that number; `LS` → `1`.

### J4. CWICR plugs

A bid line whose status is `BLANK_MISSING`, `FOOTNOTE_EXCLUDED`, or `AMBIGUOUS_TBD` **and** whose
CWICR Ref is not `-` gets a `PlugCostAdjustment` with `reason` = the status and `cwicr_id` = the
CWICR Ref. The plug amount is `unit_cost × required quantity` for per-unit CWICR rate units and
`unit_cost` for a lump-sum (`LS`) rate. All plug arithmetic uses Spec 1 solver functions (e.g.
`reconcile_revision_quantity(line_id, 0, qty, unit_cost).additional_cost_usd`). A line whose CWICR
Ref is `-` gets no plug and stays **unresolved**, triggering CNP (§J6).

### J5. Quantity reconciliation and landed cost

For `PRICED` / `INCLUDED_ZERO` lines whose vendor quantity is below the required quantity, call
`reconcile_revision_quantity(line_id, quoted, required, unit_price)` (`INCLUDED_ZERO` uses a quoted
quantity of `0`). Plugged lines are **not** reconciled. True landed cost is
`compute_true_landed_cost(printed Quote Total, plugs, revisions)`. `landed_cost_complete` is true
only when the vendor has no unresolved lines.

### J6. CNP (clarification) loop

CNP runs **only** for unresolved lines, at most **2** rounds (`cfp → propose → refine`). In
`deterministic_test` mode a **simulated** responder (labeled as simulated) returns no new pricing,
so the loop reaches `ROUND_LIMIT_REACHED`; the line stays unresolved and is flagged
`MANUAL_CHECK`.

### J7. Schedule and LD exposure

For each vendor, run Spec 1 `simulate` with that vendor's triangular distribution built on
`vendor_lead_time_node_id`. Forecast keys are `f"{vendor_id}::{node_id}"`. Contractual LD is read
at `ld_milestone_node_id`. LD class is `NO_LD_EXPOSURE` when the contractual LD exposure is `0`,
else `LD_EXPOSURE`.

### J8. OEM equivalents

Searched **only** for `LD_EXPOSURE` vendors. Candidates are the OEM-catalog families whose
`category` equals the vendor node's equipment category, recorded as data in the schedule's
`vendor_lead_time_equipment_category` field (Package A `lv_switchgear`, Package B
`centrifugal_chiller`) — never keyed on the package name. For each candidate, evaluate the
`compatibility_criteria` whose `requirement_parameter` is supplied by a governing requirement
through the **parameter bridge** below:

- any criterion on an **unverified** attribute → `MANUAL_CHECK`;
- any **verified** criterion that fails → candidate excluded;
- all verified criteria pass and at least one technical criterion is present →
  `ACCEPTABLE_EQUIVALENT`.

`EXACT_MATCH` is never emitted. An `OemEquivalentMatch` has
`original_requirement_id = f"{vendor_id}::{vendor_lead_time_node_id}"`, `candidate_oem_sku` = the
family key, `match_confidence` = `0.8` (`ACCEPTABLE_EQUIVALENT`) or `0.0` (`MANUAL_CHECK`, with the
description prefixed `MANUAL_CHECK:`), and a citation with `source_type` `oem_catalog` and `doc_id`
`oem_equivalents`.

**Parameter bridge (normative, package-independent).** A catalog criterion's
`requirement_parameter` is not a Requirement Schedule Parameter. It is supplied by the governing
requirement whose (Parameter, Unit) pair appears in this table, and by no other. Every entry
follows the naming rule `<Parameter>_<Unit lower-cased>` (`<Parameter>` alone when Unit is `-`),
but consumers MUST apply this table, not the rule. A criterion's own `unit` field (`ton`,
`kW/ton`, ...) is descriptive and is never compared to a Requirement Schedule unit string.

| Catalog `requirement_parameter` | Supplied by Parameter | Unit |
|---|---|---|
| `system_voltage_v` | `system_voltage` | `V` |
| `sccr_ka` | `sccr` | `kA` |
| `busbar_material` | `busbar_material` | `-` |
| `cooling_capacity_tons` | `cooling_capacity` | `Tons` |
| `equipment_category` | none (matched by candidate selection above) | - |
| `breaker_frame_current_a`, `interrupting_rating_ka`, `main_bus_rating_a`, `refrigerant`, `max_full_load_kw_per_ton` | none (criterion never applicable) | - |

Requirement Schedule parameters with no row here (`dual_feed_ats`, `chilled_water_flow`, the
Package B flags) supply no catalog criterion. The table is `OEM_REQUIREMENT_PARAMETER_BRIDGE` /
`OEM_UNSUPPLIED_REQUIREMENT_PARAMETERS` in `generate_datasets.py`; `validate_y_gold` fails if a
catalog criterion uses a key outside this table or an entry breaks the naming rule. Adding a
criterion key or a Parameter requires a row here first.

### J9. Prequalification

Run `score_vendor` on the vendor's registry record. A conflict keeps the `osha` field `null`
(preserved) and adds the risk trigger `CONFLICTING_EVIDENCE:<field>`.

### J10. H-CAIL decisions

Per vendor (first matching rule wins):

1. any `ALERT` / `MANUAL_CHECK` among that vendor's compliance subjects or prequal, **or** any
   unresolved bid line → `ESCALATE_MANUAL_CHECK`;
2. any `FAIL` → `HOLD_FOR_CLARIFICATION`;
3. `LD_EXPOSURE` → `HOLD_FOR_CLARIFICATION`;
4. otherwise → `RECOMMEND_AWARD` (the vendor is eligible).

Package decision:

- any BIM-element finding of `ALERT` / `MANUAL_CHECK`, or an invalid validation →
  `ESCALATE_MANUAL_CHECK`;
- else if there are eligible vendors → `RECOMMEND_AWARD`, recommending the eligible vendor with the
  lowest true landed cost;
- else if any vendor is `HOLD_FOR_CLARIFICATION` → `HOLD_FOR_CLARIFICATION`;
- else → `ESCALATE_MANUAL_CHECK`.

`requires_human_approval` is always true: a recommendation is never an award.

### J11. Document IDs

Every artifact's `doc_id` is its file stem (PDFs, IFC files such as `hyperion_revB`, and the shared
artifacts `cwicr_rates`, `oem_equivalents`, `vendor_prequal_registry`).

### `y_gold.json` shape

Written with `sort_keys=True`, two-space indent, and a trailing newline. Top-level: `schema_version`
= `1`, `package_id`, `generation_method` = `"scenario_definition"`, `oracle_notice`,
`key_conventions`, and the label sections below. Labels are derived from the scenario constants
alone (a local, plain-Python implementation of §J, with **no** import of the `aegis_procure`
specialists / services / pipeline); `validate_y_gold` then cross-checks them against the Spec 1
solvers (`resolve_precedence`, `evaluate_clause`, `classify_price_status`, `simulate`,
`score_vendor`, CWICR repository) and fails on any disagreement.

- `compliance[]`: `requirement_id`, `subject_type` (`vendor` | `ifc_element`), `subject_id`,
  `clause_id`, `parameter`, `expected_verdict`, `required_value`, `claimed_value`,
  `unit_normalized`, `citation_doc_ids`. `citation_doc_ids` is the minimum required provenance
  set for scoring (a finding must cite at least these doc IDs and may cite additional real ones,
  e.g. the previous IFC revision of a modified element); it is not an exact set.
- `bim_diffs[]`: `ifc_guid`, `change_types`, `property_changes`.
- `bid_lines[]`: `vendor_id`, `line_id`, `expected_price_status`, `required_quantity`,
  `quoted_quantity`.
- `cwicr_adjustments[]`: `vendor_id`, `line_id`, `reason`, `cwicr_id`, `plug_amount_usd`.
- `quantity_reconciliation[]`: `vendor_id`, `line_id`, `quoted_quantity`, `revised_quantity`,
  `additional_quantity`, `unit_price`, `additional_cost_usd`.
- `landed_cost[]`: `vendor_id`, `base_quoted_total_usd`, `plug_cost_total_usd`,
  `revision_adjustment_total_usd`, `true_landed_cost_usd`, `landed_cost_complete`,
  `unresolved_line_ids`.
- `schedule[]`: `forecast_node_id`, `vendor_id`, `ld_class`, `ld_exposure_lower_bound_usd`,
  `exceeds_2m`.
- `equivalents[]`: `original_requirement_id`, `candidate_oem_sku`, `expected_match_type`.
- `prequal[]`: `vendor_id`, `expected_verdict`, `conflicting_evidence`, `expected_risk_triggers`.
- `hcail`: `per_vendor`, `package_decision`, `recommended_vendor_id`, `requires_human_approval`
  (always `true`).
- `required_provenance`: `doc_ids`, `ifc_guids`, `cwicr_ids`, `oem_skus`.
### Package B y_gold (task 6.4)

Single source of truth: `PKG_B_GOLD` (a `GoldScenario` over `PKG_B_DOCUMENTS`, the
`titan_revA` / `titan_revB` chiller specs, `PKG_B_QUOTES`, `PKG_B_SCHEDULE`, the registry, CWICR,
and the OEM catalog) in `generate_datasets.py`. It is written and validated by the same generic
`build_y_gold` / `generate_y_gold` / `validate_y_gold` as Package A. `PKG_B_GOLD_EXPECTATIONS`
states the planted outcomes, and generation fails if the rule-derived labels differ from them.
GUIDs: `CH-1` `2h3te5_n5S1PVPsLavlH8L`, `CH-2` `24iNCLh2XRoOLnCl_iRd1x`, `CH-3`
`1U71FRTAPHGPV0j8ZbysPy`.

- **Precedence.** `cooling_capacity` → `23-6416-2.2.A` (>= 1000 Tons). `chilled_water_flow` →
  `RFI-209-R1` (>= 2400 GPM), superseding `23-6416-2.2.B` (>= 2200). The flags
  `factory_performance_test` → `2.5.A`, `glycol_fill` → `2.3.A`, `vibration_isolation` → `2.4.A`
  all require `true`.
- **BIM checks (latest = `titan_revB`).** `CH-1` and `CH-2` PASS on both parameters. `CH-2`
  capacity 3516.8 `kW_th` becomes 1000.0000000000001 `Tons` via `convert_quantity`, and its flow
  151.42 `L/s` is normalized against 2400 `GPM`. `CH-3` capacity is `ALERT` (claimed `None`,
  `requirement_id` `1U71FRTAPHGPV0j8ZbysPy::23-6416-2.2.A`), and its flow PASSES.
  `unit_normalized` is true for every numeric check where both units are present, including
  `Tons` vs `Tons` (Spec 1 `evaluate_clause` semantics), and false for flags and `None` claims.
- **BIM diffs.** Only `CH-3` `ADDED`.
- **Vendor compliance.** Every check passes except `VEND-CASCADE-103::RFI-209-R1` FAIL (2300 <
  2400; it would pass the superseded 2200). Boreal's `kW_th` / `L/s` declarations PASS after
  conversion.
- **Bid leveling.** Glacier: `B-02` `FOOTNOTE_EXCLUDED`, plug 22,000 (`AEGIS-CWICR-DIV23-001`),
  landed 2,004,000. Boreal: `B-01` reconciled 2 → 3 at 640,000; plugs `B-03` 35,000 (`DIV23-002`),
  `B-04` `BLANK_MISSING` 3 x 9,500 = 28,500 (`DIV23-003`), `B-05` 42,000 (`DIV23-004`); landed
  2,070,500. Cascade: `B-04` `INCLUDED_ZERO` at the full quantity 3, so it is not reconciled;
  landed 1,908,000. Every vendor's landed cost is complete, so there is no CNP.
- **Schedule (`M-22`, LD $40,000/day).** Glacier and Boreal are `NO_LD_EXPOSURE`. Boreal is near
  the boundary: analytic P(on time) = 0.875 x 0.9333 = 0.8167 (`simulate` slip probability
  0.1772), so P80 = 44.00 and simulated LD = $0. Cascade is `LD_EXPOSURE`, `exceeds_2m` true:
  analytic P80 53.27 (LD $2,594,798.08); `simulate` P80 53.196 (LD $2,574,877.25); lower bound
  $1,680,000.
- **Equivalents (Cascade only).** `TRANE-CENTRAVAC` and `YORK-YK` are both
  `ACCEPTABLE_EQUIVALENT` with `original_requirement_id` `VEND-CASCADE-103::CH-DELIVERY`. Only
  `cooling_capacity_tons` is supplied (`capacity_min_tons` <= 1000 and `capacity_max_tons` >=
  1000 both pass). `refrigerant` and `max_full_load_kw_per_ton` are not applicable.
- **Prequalification.** Glacier PASS. Boreal `MANUAL_CHECK` (`EMR_FLAG_BAND`). Cascade FAIL
  (`LICENSE_INVALID`, `SCHEDULE_VARIANCE_RISK`). No conflicting evidence.
- **H-CAIL.** Glacier `RECOMMEND_AWARD`, Boreal `ESCALATE_MANUAL_CHECK`, Cascade
  `HOLD_FOR_CLARIFICATION`. The package decision is `ESCALATE_MANUAL_CHECK` because of the
  BIM-element ALERT on `CH-3`, which outranks Glacier's eligibility. `recommended_vendor_id` is
  `null` and `requires_human_approval` is true.
