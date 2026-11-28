# Ridgeline Quote Desk

Turns incoming requests for quote (email text, PDF, Excel) into validated line items matched to
Ridgeline part numbers. A quote specialist reviews a draft instead of re-typing the RFQ and matching
competitor part numbers from memory. Nothing is sent to a customer automatically, and no prices come
from the model.

## Repository

https://github.com/usmanqadeer1/ridgeline-quote-desk

| Path | What it is |
|---|---|
| `quote_desk/readers.py` | Turns each file into plain text: email as is, PDF text + tables, Excel row by row, photo → stub |
| `quote_desk/extraction.py` | Claude extraction prompt + checks in code (part numbers and quantities must be in the document) |
| `quote_desk/customers.py` | Customer lookup in `customers.csv` with RapidFuzz (company name and email domain) |
| `quote_desk/catalog.py` | Loads catalog and cross-reference (prices are never read), size-aware text normalization |
| `quote_desk/matching.py` | Matching cascade with confidence scores, discontinued-part swap, unit conversion |
| `quote_desk/review.py` | Review rule and the short note on each line |
| `quote_desk/pipeline.py` | End to end: file → extraction → matching → `outputs/<rfq_id>.json` |
| `quote_desk/llm.py` | The single Claude call wrapper (structured output, US inference) |
| `evaluation/evaluate.py` | Scores the drafts against `answer_key/` (the only code that reads it) |
| `outputs/` | Draft quotes; `outputs/extraction/` keeps the intermediate extraction |
| `evaluation/results.json` | Latest metrics |

## How to Run

Requires Python 3.10+ and an Anthropic API key.

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # then fill in the values below
```

`.env` settings:

| Variable | Value |
|---|---|
| `LLM_PROVIDER` | `anthropic` (only backend implemented) |
| `LLM_MODEL` | `claude-sonnet-5-5` (default if empty) |
| `ANTHROPIC_API_KEY` | your key |
| `MATCH_CONFIDENCE_THRESHOLD` | `0.8` (default): matches below it are flagged for review |
| `LOG_LEVEL` | `INFO` or `WARNING` |
| `LLM_EFFORT`, `CUSTOMER_MATCH_THRESHOLD` | optional, default `medium` and `85` |

Run the pipeline and the evaluation from the repository root:

```bash
python -m quote_desk                           # every RFQ in rfqs/ -> outputs/<rfq_id>.json
python -m quote_desk rfqs/rfq_02_clearwater.pdf
python -m quote_desk --no-llm                  # code-only matching (extraction still uses Claude)
python evaluation/evaluate.py                  # score outputs/ against answer_key/ -> evaluation/results.json
python evaluation/evaluate.py --run            # re-run the pipeline on rfq_01..03 first, then score
```

Debugging entry points: `python -m quote_desk.run_extraction --text-only` shows the plain text each
reader produces (no API call); `python -m quote_desk.run_matching` prints every matching step per line.

## Approach

The design follows the constraints: the model reads documents, code checks everything it says, and
deterministic data (catalog, cross-reference, customers) decides as much as possible.

### 1. Read: no per-format templates

Each file becomes plain text: emails as received, PDFs as pdfplumber page text plus its tables, Excel
row by row with empty cells kept. There is no column mapping, so a new layout or column order needs
no code change. That was the failure mode of the previous RPA bot. Photos return a stub for now
(see Production).

### 2. Extract: Claude, then checks in code

Claude Sonnet 5.5 returns a Pydantic schema through structured outputs: customer company, contact
email, non-item rows, and per line the original text, quantity, unit, part number as written, a clear
description and a list of issues. Every call is pinned to US inference (`inference_geo="us"`).
`temperature` is not set: Sonnet 5.5 and the current API version reject it. Consistency comes from the
schema, a strict prompt and deterministic checks.

The prompt says never guess. A missing or vague quantity ("a few boxes") stays empty with an issue.
A line that depends on something outside the document ("same as last order") is flagged. "Same as above
but 1/2"" is written out as a full item. In an email thread, the latest message wins.

Code then verifies the answer:
- a part number must appear in the document and on that same line, otherwise it is dropped and flagged;
- a quantity must be a number stated in the document, otherwise it is dropped and flagged;
- company and email must be in the document before the customer is looked up in `customers.csv`,
  with RapidFuzz on the company name and email domain, never by the LLM;
- a structurally broken reply is retried once.

### 3. Match: cascade with a confidence on every match

| Order | Method | Confidence |
|---|---|---|
| 1 | Ridgeline part number on the line, found in the catalog | 1.0 |
| 2 | Cross-reference sheet | 0.95, minus 0.2 for "close sub" or "pkg qty differs", 0.1 for other notes, 0.05 if never verified or older than 3 years, 0.3 if the line's sizes disagree with the target; capped at 0.7 when duplicate rows conflict |
| 3 | Description match in plain code | up to 0.9; every size on the line (6204-2RS, 1/2-13, 5 HP, 150#, size L…) must appear exactly in the catalog item, plus a unique winner on word coverage; 0.75 max when the line has no size |
| 4 | LLM fallback | 0.8 / 0.65 / 0.5 by stated certainty; Claude picks from the top 10 catalog candidates or answers ambiguous / not carried |

The LLM can never return a part outside its candidate list: the response schema allows only those ten
part numbers, and the code checks again. Discontinued items that have a replacement are never shown to
it. After a match, a discontinued part is swapped for its replacement (`discontinued_replaced`). The
quantity is then converted to the catalog unit: a pail is one EA, and "300 EA" of a box-of-100 item
becomes 3 BX. A conversion that does not divide evenly is flagged, never rounded. Lines whose item is
unknown ("same as last order", illegible, photo) are not matched at all.

### 4. Review rule and note

A line needs review when it has any flag, has no part number, or its confidence is below 0.8. Flags
hold only things a specialist must act on (`not_carried`, `ambiguous_match`, `discontinued_replaced`,
`quantity_vague`, `low_confidence`…). Facts that need no action go in the line's short note instead,
for example "Customer unit PAIL quoted as EA", or a quantity changed later in an email thread.

### Guardrails against the constraints

| Constraint | How it is met |
|---|---|
| A person approves every quote | Output is a draft; every uncertain line carries `needs_review`, flags and a reason |
| No invented prices | `list_price` is never loaded; prompts and outputs contain no prices |
| Data stays in the US | Every Claude request sets `inference_geo="us"`; the response reports where it ran |
| Format changes broke the RPA bot | No templates: the model reads plain text, the code checks the answer |

## Evaluation

`evaluation/evaluate.py` scores the drafts against the three answer keys (rfq_01 email, rfq_02 PDF,
rfq_03 Excel; 19 lines). Key lines are paired with output lines by word overlap. A line is "wrong" if
its part number, quantity or unit differs from the key.

| Metric | Result |
|---|---|
| Extraction accuracy (line found, quantity and catalog unit correct) | 1.000 |
| Match precision (correct parts / parts given) | 1.000 |
| Match recall (correct parts / parts expected) | 1.000 |
| Correct no-match (items that must stay empty) | 2 / 2 |
| Customer ID accuracy | 1.000 |
| Review rate | 0.158 (3 of 19 lines) |
| Wrong lines that reach the draft without review | 0 |

The three reviewed lines are the right ones: "same grease as last order" (depends on outside
information), the discontinued JIC elbow swapped to RL120374 (the customer must be told), and the
chlorine test kit (not carried).

Threshold sweep (review rate / unreviewed wrong lines): 0.5–0.8 → 0.16 / 0; 0.85 → 0.21 / 0;
0.9 → 0.32 / 0; 0.95 → 0.68 / 0. So 0.8 is the highest threshold before the review queue starts to grow.

I checked that the scorer can fail by planting three errors in a copy of the outputs. It reported
precision 0.889, recall 0.941, extraction 0.947, and named the one wrong line that would not be reviewed.

Limits: 19 labelled lines show that the edge cases in these files are handled, not that accuracy holds
across 400 RFQs a week. Extraction is not bit-for-bit deterministic: across repeated runs the
answer-key RFQs came out the same, but some flags on unlabelled RFQs (05, 06) varied. The unlabelled
RFQs behave as intended: "a few boxes" and "o-rings 214" get no quantity, forklift tires are not
carried, NF-778812 (no description) is left for a specialist.

## Production

```mermaid
flowchart LR
    A[quotes@ inbox<br/>email, PDF, Excel, photo] --> B[Intake queue<br/>one job per RFQ]
    B --> C[Reader<br/>plain text, no templates]
    C --> D[Claude extraction<br/>US inference, structured output]
    D --> E[Checks in code<br/>part numbers & quantities in document]
    E --> F[Customer lookup<br/>customers.csv, RapidFuzz]
    E --> G[Matching cascade<br/>RL number, cross-reference,<br/>exact-size description, LLM top-10]
    G --> H[Replacement & unit conversion]
    F --> I[Draft quote<br/>flags, confidence, note]
    H --> I
    I --> J[Specialist review UI<br/>review lines first]
    J -->|approved| K[ERP: prices & stock<br/>from existing systems]
    K --> L[Quote sent by a person]
    J -->|corrections| M[Feedback store]
    M --> N[Cross-reference updates<br/>& weekly evaluation]
    N --> G
```

### Rollout

- **Shadow mode first.** For two to four weeks, run the pipeline beside the specialists without showing
  the drafts. Compare against what they actually quote, and grow the labelled set from about 19 lines
  to a few hundred. Tune the 0.8 threshold on that data, not on three files.
- **Then draft mode.** Specialists open the draft; lines marked review come first. The goal is the
  35 + 40 minutes per RFQ, measured as time-to-approve, not model accuracy.

### Operations

- **Data residency.** All Claude calls run with `inference_geo="us"`. The response reports where
  inference ran, and that is logged. Amazon Bedrock in a US region is the alternative backend if IT
  prefers AWS: `LLM_PROVIDER` is already in the config, but only `anthropic` is implemented today.
- **Cost.** Extraction measured about 4,000 input and 600–1,000 output tokens per RFQ, around $0.02
  per RFQ at Sonnet 5.5 list prices with US inference. That is under $10 a week for 400 RFQs, plus
  occasional matching fallback calls.
- **Monitoring.** Track per week: review rate, the share of approved lines the specialist changed
  (the real "slipped through" rate), not-carried and no-match counts, LLM errors, and refusals. A
  rising review rate usually means a new RFQ format or a stale cross-reference.
- **Feedback loop.** Every specialist correction of a competitor part number becomes a proposed
  cross-reference row with a `last_verified` date, approved by the catalog owner. That repairs the
  half-maintained sheet instead of relying on memory.
- **Failure handling.** One RFQ failing never stops the batch: it becomes a one-line draft flagged
  `pipeline_error` for manual entry. Refusals and truncated replies are errors, never empty results.
  
### Visual Diagram
https://claude.ai/artifact/7QwsNiePegxGwRaV7Wftwo

### Next steps

1. Photos: send images to Claude vision with the same schema and the same checks in code (rfq_04 is a
   stub today).
2. Multi-page PDFs and very long threads: split by page and merge lines; replies are capped at 16k
   output tokens today.
3. Pricing and stock: after approval, look up prices and availability by part number in the ERP and
   pick the warehouse (DAL, PHX, ATL). Discount approval stays with the rules engine the other team owns.
4. Tests: turn the planted-error check and the reader and normalizer cases into a pytest suite, and run
   the evaluation in CI on every prompt change.
