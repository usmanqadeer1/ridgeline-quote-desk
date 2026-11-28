# Ridgeline Quote Desk: how an RFQ becomes an approved quote

This page shows every step an RFQ goes through, from the moment it arrives to the moment a quote
specialist approves it, and every rule the system applies on the way.

The pipeline is built on one rule: **the model proposes, the code verifies, a person approves.**
Claude reads the document and proposes line items. Plain code then checks each item against the
document and the catalog. Nothing reaches a customer unless a specialist has approved it.

**How to read the diagrams**

| Style | Meaning |
|---|---|
| Purple box | A Claude call (US inference only) |
| Blue box | A check done in code (same input, same result every time) |
| Orange box | A flag or a line sent to the specialist for review |
| Green box | Output written to disk / approved result |
| Grey dashed box | Production component around the pipeline (intake queue, review screen, ERP), planned for rollout, not yet built |
| Cylinder | Reference data (read-only) |

---

## 1. Overview

```mermaid
flowchart LR
    A(["RFQ arrives<br/>email, PDF, Excel, photo"]) --> B["Reader<br/>file to plain text"]
    B --> C["Claude extraction<br/>line items + issues"]
    C --> D["Checks in code<br/>everything must be in the document"]
    D --> E["Customer lookup"]
    D --> F["Matching cascade<br/>RL number, cross-reference,<br/>description, Claude top 10"]
    F --> G["Replacement and<br/>unit conversion"]
    E --> H["Review rule<br/>flags, confidence, note"]
    G --> H
    H --> I["Draft quote<br/>outputs/rfq_id.json"]
    I --> J["Specialist review"]
    J -->|approved| K(["Quote sent by a person"])
    J -->|corrections| L["Feedback into<br/>the cross-reference"]
    L -.-> F

    classDef llm fill:#efe7fb,stroke:#7c4dcc,color:#2d1b52
    classDef code fill:#e6f0fb,stroke:#2f6db3,color:#13304f
    classDef out fill:#e6f5ea,stroke:#2e8b4f,color:#123d22
    classDef prod fill:#f3f3f3,stroke:#888,stroke-dasharray:5 4,color:#333
    class C llm
    class B,D,E,F,G,H code
    class I out
    class A,J,K,L prod
```

---

## 2. Full pipeline with every rule

```mermaid
flowchart TD

    %% ================= 1. INTAKE =================
    subgraph S1["1 · Intake (production)"]
        direction TB
        IN1(["RFQ arrives at the quotes inbox<br/>email body, forwarded thread or attachment"])
        IN2["Intake queue: one job per RFQ file<br/>rfq_id = file name without extension"]
        IN3{"File type?"}
        IN1 --> IN2 --> IN3
    end

    %% ================= 2. READER =================
    subgraph S2["2 · Reader (readers.py): no templates, no column mapping"]
        direction TB
        RD1["Email .txt / .eml<br/>text exactly as received<br/>decoded UTF-8, then Windows-1252, then lossless fallback"]
        RD2["PDF<br/>page text from pdfplumber<br/>then every table again as pipe-separated rows"]
        RD3["Excel .xlsx / .xlsm / .xls<br/>every sheet, every row as 'Row N:'<br/>empty cells kept as an #lt;empty#gt; marker<br/>formula results, not formulas"]
        RD4["Photo or scan<br/>png, jpg, gif, webp, tif, bmp, heic<br/>no OCR yet: becomes a stub"]
        RD5["Any other format<br/>rejected as unsupported"]
        RD6{"Any readable text?"}
        RD1 --> RD6
        RD2 --> RD6
        RD3 --> RD6
    end

    IN3 -->|email| RD1
    IN3 -->|pdf| RD2
    IN3 -->|spreadsheet| RD3
    IN3 -->|image| RD4
    IN3 -->|other| RD5

    STUB["Stub draft: one line, needs_review<br/>flag stub (+ empty_document or extraction_failed)<br/>note: key this RFQ in by hand"]
    RD4 --> STUB
    RD6 -->|no| STUB

    %% ================= 3. EXTRACTION =================
    subgraph S3["3 · Claude extraction (extraction.py, llm.py)"]
        direction TB
        EX1["One structured-output call per RFQ<br/>model claude-sonnet-5-5, effort medium<br/>inference_geo = us: data never leaves the US<br/>max 16,000 output tokens, no temperature<br/>reply must match the LLMExtraction JSON schema"]
        EX2["Prompt rules: never guess, leave it empty and say why<br/>• one line per requested item, document order, no merge, split or skip<br/>• quantity only when an explicit number is written<br/>• sizes, dash numbers, thread pitches, grades, pressure classes are never quantities<br/>• part number only if written on THIS line, copied exactly, never corrected or invented<br/>• never a Ridgeline number that is not in the document<br/>• bearing, belt, O-ring, thread and chain sizes go in the description<br/>• 'same as above but 1/2 inch': full item written out + link to that line<br/>• 'same as last order': flagged, no product picked<br/>• email thread: newest message wins, cancelled items are left out<br/>• PDF items appear twice, extracted once<br/>• never prices, stock or lead times"]
        EX3["Model reports issues per line (9 codes)<br/>quantity_missing, quantity_vague, unit_missing, unit_ambiguous,<br/>depends_on_external_info, item_ambiguous, references_other_line,<br/>changed_later_in_thread, illegible_or_unclear"]
        EX4{"Call succeeded?<br/>no API or network error, no refusal,<br/>not cut off at the token limit"}
        EX5{"Reply well formed?<br/>at least 1 line, no empty line"}
        EX6["Retry once (max 2 attempts)<br/>document flag extraction_retried"]
        EX7["Keep the last reply<br/>document flag extraction_malformed<br/>the line checks flag every bad line"]
        EX1 --> EX2 --> EX3 --> EX4
        EX4 -->|yes| EX5
        EX5 -->|no, attempt 1| EX6 --> EX1
        EX5 -->|no, attempt 2| EX7
    end

    RD6 -->|yes| EX1
    EX4 -->|no| STUB

    %% ================= 4. GROUNDING =================
    subgraph S4["4 · Checks in code: the model proposes, the code verifies (extraction.py)"]
        direction TB
        GR1["Line text<br/>list bullets and cell markers removed<br/>≥ 90% of its words must be in the document<br/>else as_written_not_in_document"]
        GR2["Part number<br/>must appear in the document, else dropped: part_number_not_in_document<br/>must appear on this line's own text, else dropped: part_number_not_on_line"]
        GR3["Quantity<br/>must be above 0 and written as a number or number word<br/>in the quoted snippet or on the line, else dropped: quantity_not_in_document<br/>no quantity at all: quantity_missing"]
        GR4["Unit upper-cased<br/>'same as' link must point to another existing line<br/>else dropped: invalid_line_reference"]
        GR5["Company name must appear in the text or the email domain (fuzzy ≥ 90)<br/>else company_not_in_document<br/>contact email must appear verbatim, else email_not_in_document<br/>non-item rows (delivery notes, comments) ≥ 90% in the document"]
        GR6["Any review-level issue or dropped value<br/>marks the line needs_human_review"]
        GR1 --> GR2 --> GR3 --> GR4 --> GR6
        GR5
    end

    EX5 -->|yes| GR1
    EX7 --> GR1
    EX5 -->|yes| GR5
    EX7 --> GR5

    %% ================= REFERENCE DATA =================
    subgraph DATA["Reference data: loaded once, read-only"]
        direction LR
        DB1[("customers.csv<br/>10 customers")]
        DB2[("products.csv<br/>200 items: unit, status, replaced_by<br/>list_price is never read")]
        DB3[("cross_reference.csv<br/>52 rows: notes, last_verified<br/>duplicate rows kept to expose conflicts")]
    end

    %% ================= 5. CUSTOMER =================
    subgraph S5["5 · Customer lookup (customers.py): RapidFuzz, no LLM"]
        direction TB
        CU1["Company name vs customer names<br/>WRatio score"]
        CU2["Email domain vs customer names<br/>label before the TLD, at least 4 characters<br/>ignores ridgelinesupply, gmail, yahoo,<br/>outlook, hotmail, aol, icloud"]
        CU3{"Best score ≥ 85?"}
        CU4["customer_id + customer_name on the draft<br/>company match preferred over domain<br/>customer_conflict if the two disagree"]
        CU5["customer_not_found<br/>customer left empty for the specialist"]
        CU1 --> CU3
        CU2 --> CU3
        CU3 -->|yes| CU4
        CU3 -->|no| CU5
    end

    GR5 --> CU1
    GR5 --> CU2
    DB1 -.-> CU1
    DB1 -.-> CU2

    %% ================= 6. MATCHING =================
    subgraph S6["6 · Matching cascade, per line, first hit wins (matching.py)"]
        direction TB
        MA1{"Step 1: Ridgeline number<br/>RL + 6 digits on the line?"}
        MA1a["In the catalog<br/>confidence 1.00"]
        MA1b["Not in the catalog<br/>flag unknown_ridgeline_part"]
        MA2{"Step 2: competitor number<br/>in the cross-reference?"}
        MA2a["Confidence starts at 0.95<br/>− 0.20 note 'close sub': xref_close_substitute<br/>− 0.20 note 'pkg qty differs': xref_pkg_qty_differs<br/>− 0.10 any other note<br/>− 0.05 never verified, or verified more than 3 years ago<br/>− 0.30 line size not in the target item: xref_size_mismatch<br/>never below 0.10"]
        MA2b["Duplicate rows that disagree<br/>the line's sizes pick one: capped at 0.70<br/>sizes cannot decide: xref_conflict, no match"]
        MA2c["Target part not in the catalog<br/>xref_target_missing"]
        MA3{"Does the RFQ identify the item?<br/>blocked by depends_on_external_info,<br/>illegible_or_unclear, as_written_missing"}
        MA3a["Skipped: no guessing<br/>the specialist identifies the item"]
        MA3b["No usable words or sizes<br/>no_usable_description"]
        MA4{"Step 3: description search, code only"}
        MA4a["Normalize both sides: inches, ft, lb, hp, psi, grade,<br/>S to XXL sizes, synonyms (bolt = screw), plurals, stop words<br/>stop if more than 34% of the words are unknown to the catalog<br/>every size on the line must appear exactly in the candidate<br/>≥ 75% of the words covered and a lead ≥ 0.10 over the runner-up"]
        MA4b["Confidence with sizes: min(0.90, 0.65 + 0.25 × coverage)<br/>− 0.05 if the lead is below 0.25<br/>words only, no size: min(0.75, 0.50 + 0.25 × coverage)<br/>so a word-only match is always reviewed"]
        MA5{"Step 4: Claude picks from the top 10 candidates<br/>skipped with --no-llm"}
        MA5a["Answer limited by the JSON schema to the 10 listed part numbers,<br/>checked again in code: llm_invalid_choice<br/>match: certainty high 0.80, medium 0.65, low 0.50<br/>max 4,000 tokens, same US pinning"]
        MA5b["ambiguous: ambiguous_match<br/>not carried: not_carried<br/>API failure: llm_error"]
        MA6["Nothing found<br/>no_match"]

        MA1 -->|yes| MA1a
        MA1 -->|"RL-like, unknown"| MA1b --> MA2
        MA1 -->|no| MA2
        MA2 -->|"yes, one target"| MA2a
        MA2 -->|"yes, conflicting rows"| MA2b
        MA2 -->|"target missing"| MA2c
        MA2 -->|no match| MA3
        MA2b -->|undecided| MA3
        MA2c --> MA3
        MA3 -->|no| MA3a
        MA3 -->|"no words"| MA3b
        MA3 -->|yes| MA4
        MA4 --> MA4a
        MA4a -->|"unique winner"| MA4b
        MA4a -->|"tie or no candidate"| MA5
        MA5 -->|match| MA5a
        MA5 -->|"ambiguous, not carried or failed"| MA5b
        MA5 -->|"skipped with --no-llm"| MA6
    end

    GR6 --> MA1
    DB2 -.-> MA1
    DB3 -.-> MA2
    DB2 -.-> MA4

    %% ================= 7. AFTER A MATCH =================
    subgraph S7["7 · After a match (matching.py)"]
        direction TB
        PM1["RFQ leaves a spec open (item_ambiguous)<br/>confidence capped at 0.60, except an RL number"]
        PM2["Discontinued part: follow replaced_by to an active part<br/>flag discontinued_replaced, confidence capped at 0.90<br/>no replacement: discontinued_no_replacement"]
        PM3["Quantity to the catalog unit<br/>no unit stated: catalog unit used<br/>same unit or alias (boxes = BX, pcs = EA): catalog unit<br/>pail, drum, kit, set and similar sold as EA: EA<br/>EA to BX, PK or CS only when it divides exactly by the pack size: unit_converted<br/>otherwise quantity kept as written: unit_conversion_not_exact or unit_mismatch<br/>unit_ambiguous: kept, catalog unit added to the note"]
        PM1 --> PM2 --> PM3
    end

    MA1a --> PM1
    MA2a --> PM1
    MA2b -->|decided| PM1
    MA4b --> PM1
    MA5a --> PM1

    %% ================= 8. REVIEW RULE =================
    subgraph S8["8 · Review rule (review.py)"]
        direction TB
        RV1["Facts that need no action move from flags to the note<br/>unit_missing, references_other_line, changed_later_in_thread,<br/>unit_converted, other cross-reference notes"]
        RV2["Confidence below 0.80<br/>adds low_confidence with the reasons"]
        RV3{"needs_review?<br/>any flag OR no part number<br/>OR confidence below 0.80"}
        RV4["Short note: the 2 most important reasons first,<br/>then facts, at most 240 characters"]
        RV5["Line marked REVIEW<br/>specialist must act"]
        RV6["Line ready as drafted<br/>specialist still approves"]
        RV1 --> RV2 --> RV3
        RV3 -->|yes| RV5 --> RV4
        RV3 -->|no| RV6 --> RV4
    end

    PM3 --> RV1
    MA3a --> RV1
    MA3b --> RV1
    MA5b --> RV1
    MA6 --> RV1
    STUB -.->|"stub lines pass through unmatched"| RV1

    %% ================= 9. OUTPUT =================
    subgraph S9["9 · Draft quote output (pipeline.py)"]
        direction TB
        OU1["outputs/rfq_id.json: the draft quote<br/>rfq_id, customer_id, customer_name, non_item_rows<br/>per line: as_written, quantity, unit, ridgeline_part_number,<br/>match_method, confidence, needs_review, flags, note"]
        OU2["outputs/extraction/rfq_id.json<br/>full checked extraction, kept for audit and evaluation"]
        OU3["Any crash becomes a one-line draft<br/>flag pipeline_error: key this RFQ in by hand<br/>the rest of the batch keeps running"]
        OU4["Logs: model, tokens, stop reason, inference region, request id<br/>no document text, no API key"]
    end

    RV4 --> OU1
    CU4 --> OU1
    CU5 --> OU1
    GR6 -.-> OU2

    %% ================= 10. SPECIALIST =================
    subgraph S10["10 · Specialist review and approval (production)"]
        direction TB
        SP1["Review screen<br/>REVIEW lines first, original RFQ beside the draft<br/>flag and note explain each line"]
        SP2{"Specialist decision"}
        SP3["Corrections<br/>part number, quantity, unit, customer"]
        SP4["Feedback store<br/>corrected competitor numbers become proposed<br/>cross-reference rows with a last_verified date,<br/>approved by the catalog owner"]
        SP5(["Draft approved"])
        SP6["After approval: prices and stock from the ERP<br/>warehouse DAL, PHX or ATL<br/>discounts by the existing rules engine"]
        SP7(["Quote sent by a person<br/>nothing is sent to a customer automatically"])
        SP1 --> SP2
        SP2 -->|"changes needed"| SP3 --> SP4
        SP3 --> SP5
        SP2 -->|approve| SP5 --> SP6 --> SP7
    end

    OU1 --> SP1
    OU3 --> SP1
    SP4 -.->|"updates"| DB3

    %% ================= STYLES =================
    classDef llm fill:#efe7fb,stroke:#7c4dcc,color:#2d1b52
    classDef code fill:#e6f0fb,stroke:#2f6db3,color:#13304f
    classDef flag fill:#fff1e0,stroke:#d9822b,color:#4a2a07
    classDef out fill:#e6f5ea,stroke:#2e8b4f,color:#123d22
    classDef prod fill:#f3f3f3,stroke:#888,stroke-dasharray:5 4,color:#333
    classDef data fill:#fafafa,stroke:#555,color:#222

    class EX1,EX2,EX3,MA5,MA5a llm
    class RD1,RD2,RD3,RD6,EX4,EX5,GR1,GR2,GR3,GR4,GR5,CU1,CU2,CU3,CU4,MA1,MA1a,MA2,MA2a,MA3,MA4,MA4a,MA4b,PM1,PM2,PM3,RV1,RV2,RV3,RV4 code
    class RD4,RD5,STUB,EX6,EX7,GR6,CU5,MA1b,MA2b,MA2c,MA3a,MA3b,MA5b,MA6,RV5,OU3 flag
    class OU1,OU2,OU4,RV6,SP5,SP7 out
    class IN1,IN2,IN3,SP1,SP2,SP3,SP4,SP6 prod
    class DB1,DB2,DB3 data
```

---

## 3. Every number the pipeline uses

| Rule | Value | Where | Effect |
|---|---|---|---|
| Review threshold | 0.80 | `MATCH_CONFIDENCE_THRESHOLD` | A match below it is flagged `low_confidence` and reviewed |
| Customer match | 85 / 100 | `CUSTOMER_MATCH_THRESHOLD` | Below it, `customer_not_found` |
| Company must be in document | fuzzy ≥ 90 | extraction.py | Otherwise the company is dropped |
| Line text must be in document | ≥ 90% of words | extraction.py | Otherwise `as_written_not_in_document` |
| Extraction attempts | 2 | extraction.py | One retry on a malformed reply |
| Extraction reply size | 16,000 tokens | llm.py | Cut off: treated as an error, not as an empty result |
| Matching reply size | 4,000 tokens | matching.py | One short decision per line |
| Ridgeline part number on the line | 1.00 | matching.py | Exact catalog hit |
| Cross-reference base | 0.95 | matching.py | Minus the penalties in step 2 |
| Cross-reference conflict, resolved by size | cap 0.70 | matching.py | Always reviewed |
| Description match with sizes | 0.65 to 0.90 | matching.py | Coverage ≥ 75%, lead ≥ 0.10 |
| Description match, words only | at most 0.75 | matching.py | Always reviewed |
| Claude pick | 0.80 / 0.65 / 0.50 | matching.py | High / medium / low certainty |
| Claude candidate list | top 10 | matching.py | Answer must be one of them |
| Unknown words limit | 34% | matching.py | Above it the item is probably not carried |
| Spec left open | cap 0.60 | matching.py | Always reviewed |
| Discontinued, replaced | cap 0.90 | matching.py | Flag tells the specialist to inform the customer |
| Note length | 2 reasons, 240 characters | review.py | Short enough to read at a glance |

## 4. Fixed constraints

- **US data residency.** Every Claude call sets `inference_geo = "us"`, and the region that served it is logged.
- **No prices.** `list_price` is never read from `products.csv`, so a price cannot appear in a prompt, a match or a draft. Pricing comes from the ERP after approval.
- **No invented values.** A part number, quantity, company or email the model returns that is not in the document is dropped and the line is flagged.
- **No guessing on unknown items.** "Same as last order", illegible text and missing descriptions are never matched to a product. The specialist identifies them.
- **Claude cannot invent a part number in matching.** The reply schema only allows the 10 listed part numbers, and the code checks the answer again.
- **No templates.** The reader passes documents as text, so a new customer layout or column order needs no code change.
- **One failure never stops the batch.** A file that fails becomes a one-line draft flagged `pipeline_error`.
- **A person approves every quote.** The pipeline writes drafts only.

## 5. Flags a specialist can see

| Flag | Raised by | What the specialist does |
|---|---|---|
| `stub`, `empty_document`, `extraction_failed`, `pipeline_error` | Reader, extraction, pipeline | Key the RFQ in by hand |
| `quantity_missing`, `quantity_vague`, `quantity_not_in_document` | Extraction, checks | Confirm the quantity |
| `unit_ambiguous`, `unit_mismatch`, `unit_conversion_not_exact` | Extraction, unit step | Confirm the unit |
| `depends_on_external_info`, `illegible_or_unclear`, `item_ambiguous` | Extraction | Identify the item, often with the customer |
| `part_number_not_in_document`, `part_number_not_on_line`, `as_written_not_in_document`, `invalid_line_reference` | Checks | Compare the line with the original RFQ |
| `unknown_ridgeline_part` | Matching step 1 | Check the RL number the customer wrote |
| `xref_close_substitute`, `xref_pkg_qty_differs`, `xref_size_mismatch`, `xref_conflict`, `xref_target_missing` | Matching step 2 | Check the cross-reference row, tell the customer about substitutes |
| `ambiguous_match`, `not_carried`, `no_match`, `no_usable_description`, `llm_error`, `llm_invalid_choice` | Matching steps 3 and 4 | Choose the item or decline the line |
| `discontinued_replaced`, `discontinued_no_replacement` | After a match | Tell the customer about the substitution |
| `low_confidence` | Review rule | Confirm the suggested part |

Shown in the note only, never a flag: unit taken from the catalog, a resolved "same as above" line,
a quantity changed later in an email thread, an exact unit conversion, other cross-reference notes.
