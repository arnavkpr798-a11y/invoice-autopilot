"""
invoice_extractor.py — Send a PDF to the Claude API and extract invoice data.

The PDF is converted to base64 and sent as a document block to Claude Opus 4.6.
Claude is instructed to return a single JSON object (no other text) with the
exact keys listed in INVOICE_FIELDS below.

If Claude returns malformed JSON, the extractor raises ValueError so the caller
can log and continue to the next email rather than crashing.
"""

import base64
import json
import logging
import os
import re
from datetime import date, datetime

import anthropic
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

# Input formats Claude commonly returns, tried in order
_DATE_INPUT_FORMATS = [
    "%Y-%m-%d",   # ISO 8601          — 2024-03-15
    "%d/%m/%Y",   # AU/UK already     — 15/03/2024
    "%m/%d/%Y",   # US format         — 03/15/2024
    "%d-%m-%Y",   # dash-separated    — 15-03-2024
    "%d %B %Y",   # long month        — 15 March 2024
    "%d %b %Y",   # short month       — 15 Mar 2024
    "%B %d, %Y",  # US long           — March 15, 2024
    "%b %d, %Y",  # US short          — Mar 15, 2024
    "%d/%m/%y",   # 2-digit year      — 15/03/24
    "%Y/%m/%d",   # alt ISO           — 2024/03/15
]

_AU_DATE_FORMAT = "%d/%m/%Y"


def _to_au_date(value: str) -> str:
    """Convert *value* to DD/MM/YYYY.

    Returns the original string unchanged if it is blank, already in the
    target format, or cannot be parsed — so callers never crash.
    """
    if not value or not value.strip():
        return value

    stripped = value.strip()

    for fmt in _DATE_INPUT_FORMATS:
        try:
            return datetime.strptime(stripped, fmt).strftime(_AU_DATE_FORMAT)
        except ValueError:
            continue

    # Unparseable — log and pass through rather than crash
    logger.warning("Could not reformat date %r to AU format — leaving as-is.", stripped)
    return stripped


# ---------------------------------------------------------------------------
# Ordered list of fields we want — each becomes its own column in the sheet.
INVOICE_FIELDS = [
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "due_date",
    "payment_status",
    "line_items",
    "subtotal",
    "gst_amount",
    "total_amount",
    "currency",
    "supplier_abn",
    "payment_terms",
    "line_items_summary",
]

_EXTRACTION_PROMPT = """\
You are an expert invoice parser. Analyse the attached PDF invoice and return \
ONLY a valid JSON object — no markdown, no prose, no code fences, just raw JSON.

The JSON object must contain exactly these keys:

  vendor_name        — string: name of the company or vendor issuing the invoice
  invoice_number     — string: the invoice / reference number
  invoice_date       — string: date the invoice was issued (ISO 8601 if possible, e.g. "2024-03-15")
  due_date           — string: payment due date in ISO 8601 format (e.g. "2024-04-15"). Search
                       thoroughly — check the footer, terms and conditions section, payment
                       instructions, and any small print. If a payment period is stated (e.g.
                       "payment within 30 days") calculate the due date from the invoice date.
                       Use "" only if genuinely absent.
  payment_status     — string: intelligently determine whether the invoice has been paid.
                       Return "Paid" if the document is a receipt, or if it contains language
                       such as "payment received", "paid in full", "thank you for your payment",
                       "amount paid", "receipt of payment", "settled", or any other clear
                       confirmation that payment has already been made.
                       Return "Unpaid" if the document is an invoice or bill with no payment
                       confirmation — i.e. it is requesting payment rather than acknowledging it.
                       Return "Unknown" if the document is ambiguous and payment status cannot
                       be determined from the content.
                       Do not default to "Unpaid" without considering the document content.
  line_items         — string: a brief human-readable summary of the line items and quantities
  subtotal           — string: pre-tax subtotal amount, include currency symbol if shown
  gst_amount         — string: GST / VAT / tax amount, include currency symbol if shown, or "0" if none
  total_amount       — string: final total amount due, include currency symbol if shown
  currency           — string: three-letter ISO 4217 currency code (e.g. "AUD", "NZD", "USD").
                       Detect from currency symbols ($, NZ$, A$, £, €), explicit currency labels,
                       or the supplier's country. Default to "AUD" if the supplier is Australian
                       and no other currency is indicated.
  supplier_abn       — string: the supplier's Australian Business Number if present, formatted as
                       "XX XXX XXX XXX" (11 digits with spaces). Use "" if not shown.
  payment_terms      — string: payment terms such as "Net 30" or "Due on receipt". Search the full
                       document including footer, terms section, and small print. If a due date is
                       present but no explicit terms label, infer terms from the gap between invoice
                       date and due date (e.g. 30 days → "Net 30"). Use "" only if genuinely absent.
  line_items_summary — string: a concise 5–8 word summary of what was purchased (e.g.
                       "Web design and hosting services Q1", "Office furniture and installation").
                       Do not list individual items — capture the essence of the purchase.

If a field cannot be determined from the document, use an empty string "".
Do not add any extra keys. Output ONLY the JSON object.
"""


class InvoiceExtractor:
    """Extract structured invoice data from a PDF using Claude Opus 4.6."""

    def __init__(self) -> None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise EnvironmentError(
                "ANTHROPIC_API_KEY is not set. "
                "Add it to your .env file or environment."
            )
        self._client = anthropic.Anthropic(api_key=api_key)
        logger.info("InvoiceExtractor initialised (model: claude-opus-4-6).")

    def extract(self, pdf_bytes: bytes) -> dict[str, str]:
        """Send *pdf_bytes* to Claude and return a dict with INVOICE_FIELDS keys.

        Raises:
            ValueError  — if Claude's response cannot be parsed as valid JSON
                          with the expected structure.
            anthropic.APIError — on API communication failures (let caller handle).
        """
        b64_pdf = base64.standard_b64encode(pdf_bytes).decode("utf-8")

        logger.debug("Sending %.1f KB PDF to Claude …", len(pdf_bytes) / 1024)

        # Use streaming for large PDFs to avoid HTTP timeouts
        with self._client.messages.stream(
            model="claude-opus-4-6",
            max_tokens=4096,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "document",
                            "source": {
                                "type": "base64",
                                "media_type": "application/pdf",
                                "data": b64_pdf,
                            },
                        },
                        {
                            "type": "text",
                            "text": _EXTRACTION_PROMPT,
                        },
                    ],
                }
            ],
        ) as stream:
            response = stream.get_final_message()

        # Extract the text content from the response
        text_blocks = [b for b in response.content if b.type == "text"]
        if not text_blocks:
            raise ValueError("Claude returned no text content.")

        raw_text = text_blocks[0].text.strip()
        logger.debug("Claude raw response: %s", raw_text[:500])

        # Strip accidental markdown fences if Claude added them
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```[a-zA-Z]*\n?", "", raw_text)
            raw_text = re.sub(r"\n?```$", "", raw_text.strip())

        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Claude response is not valid JSON: {exc}\nRaw: {raw_text[:300]}"
            ) from exc

        if not isinstance(data, dict):
            raise ValueError(
                f"Expected a JSON object, got {type(data).__name__}: {raw_text[:200]}"
            )

        # Normalise: ensure all expected keys are present (use "" as default)
        normalised: dict[str, str] = {}
        for field in INVOICE_FIELDS:
            value = data.get(field, "")
            normalised[field] = str(value) if value is not None else ""

        # Log any unexpected extra keys Claude may have included
        extra_keys = set(data.keys()) - set(INVOICE_FIELDS)
        if extra_keys:
            logger.warning("Claude returned unexpected keys (ignored): %s", extra_keys)

        # Reformat date fields to Australian format (DD/MM/YYYY)
        for date_field in ("invoice_date", "due_date"):
            normalised[date_field] = _to_au_date(normalised[date_field])

        # Add processing timestamp in Australian format
        normalised["date_processed"] = date.today().strftime(_AU_DATE_FORMAT)

        logger.info(
            "Extraction successful: vendor=%r invoice_number=%r total=%r",
            normalised.get("vendor_name"),
            normalised.get("invoice_number"),
            normalised.get("total_amount"),
        )
        return normalised
