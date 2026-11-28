"""Pydantic schemas.

LLMExtraction is what the model must return (sent as a JSON schema through
structured outputs). ExtractedRFQ is the result after code-side validation.
"""

from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import BaseModel, Field

IssueCode = Literal[
    "quantity_missing",         # no quantity stated for the line
    "quantity_vague",           # "a few", "some", "the usual", ranges
    "unit_missing",             # quantity given but no unit of measure
    "unit_ambiguous",           # e.g. "300 (we usually get boxes)": pieces or boxes?
    "depends_on_external_info", # "same as last order", "the usual": needs data outside the document
    "item_ambiguous",           # the item itself can't be pinned down from the text
    "references_other_line",    # "same as above but 1/2\"": resolved from another line
    "changed_later_in_thread",  # a later message in the thread changed this line
    "illegible_or_unclear",     # text is garbled or unreadable
]


# --------------------------------------------------------------------------
# What the model returns
# --------------------------------------------------------------------------

class LLMLineIssue(BaseModel):
    code: IssueCode
    detail: str = Field(description="One short sentence saying what is wrong or what was resolved.")


class LLMLine(BaseModel):
    as_written: str = Field(
        description="The line copied character for character from the document. "
        "For a table or spreadsheet row, the non-empty cells of that row joined with a single space."
    )
    quantity: Optional[float] = Field(
        description="The quantity the customer wants, only if stated explicitly as a number. "
        "null if missing or vague (\"a few\", \"some\", \"the usual\")."
    )
    quantity_source: Optional[str] = Field(
        description="The exact snippet of the document that states the quantity, copied verbatim "
        "(e.g. \"x 3\", \"qty 24\", \"bump the gaskets to 40\"). null when quantity is null."
    )
    unit: Optional[str] = Field(
        description="Unit of measure as the customer stated it, upper-cased abbreviation when obvious: "
        "EA, BX, CS, PK, PR, FT, RL, or the customer's own word (e.g. PAIL). null if not stated."
    )
    part_number: Optional[str] = Field(
        description="A part number written on THIS line, copied exactly as written (any supplier's or Ridgeline's). "
        "null if this line has none. Never take it from another line, never construct or correct one."
    )
    description: str = Field(
        description="A clear, complete description of the item using only facts in the document "
        "(type, size, spec, material). If the line refers to another line, write out the full item."
    )
    references_line: Optional[int] = Field(
        description="1-based index (within this lines list) of the line this one copies its spec from, else null."
    )
    issues: list[LLMLineIssue] = Field(description="Every problem or assumption on this line; empty list if none.")


class LLMExtraction(BaseModel):
    customer_company: Optional[str] = Field(
        description="The requesting customer's company name as written in the document, null if not stated. "
        "Never Ridgeline itself, never a competitor/supplier named in the document."
    )
    contact_email: Optional[str] = Field(description="The customer contact's email address as written, else null.")
    non_item_rows: list[str] = Field(
        description="Rows or sentences inside the item list/table that are not items "
        "(delivery notes, instructions, comments), copied verbatim."
    )
    lines: list[LLMLine] = Field(description="One entry per requested item, in document order.")


# --------------------------------------------------------------------------
# After code-side validation
# --------------------------------------------------------------------------

class ExtractedLine(BaseModel):
    line: int
    as_written: str
    quantity: Optional[Union[int, float]]
    unit: Optional[str]
    part_number: Optional[str]
    description: str
    references_line: Optional[int] = None
    flags: list[str] = Field(default_factory=list)
    needs_review: bool
    notes: list[str] = Field(default_factory=list)


class CustomerMatch(BaseModel):
    customer_id: Optional[str]
    customer_name: Optional[str]
    score: float
    matched_on: Optional[str]   # "company" | "email_domain" | None


class QuoteLine(BaseModel):
    """One line of the draft quote (the format check_submission.py expects in outputs/)."""
    line: int
    as_written: str
    quantity: Optional[Union[int, float]]
    unit: Optional[str]
    ridgeline_part_number: Optional[str]
    match_method: Optional[Literal["ridgeline_part_number", "cross_reference", "description", "llm"]]
    confidence: Optional[float] = Field(ge=0, le=1)
    needs_review: bool
    flags: list[str]
    note: Optional[str] = None


class QuoteDraft(BaseModel):
    rfq_id: str
    customer_id: Optional[str]
    customer_name: Optional[str]
    lines: list[QuoteLine]
    non_item_rows: list[str] = Field(default_factory=list)


class ExtractedRFQ(BaseModel):
    rfq_id: str
    source_file: str
    source_format: str
    company_as_written: Optional[str]
    contact_email: Optional[str]
    customer: CustomerMatch
    non_item_rows: list[str]
    lines: list[ExtractedLine]
    model: Optional[str] = None
    document_flags: list[str] = Field(default_factory=list)
