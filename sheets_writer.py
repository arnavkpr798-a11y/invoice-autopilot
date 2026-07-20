"""
sheets_writer.py — Google Sheets integration via gspread + Service Account.

Responsibilities:
  - Authenticate using a Google Service Account (credentials.json)
  - Open the target spreadsheet identified by GOOGLE_SHEET_ID in .env
  - Write a bold header row on first use
  - Append each new invoice as a row
  - Format currency columns as numbers (Sheets number format)
"""

import logging
import os
from datetime import date, datetime

import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

load_dotenv()

logger = logging.getLogger(__name__)

# Scopes required by the Sheets + Drive APIs
_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

# Path to the Service Account JSON key file
_SA_CREDENTIALS_PATH = os.environ.get("GOOGLE_SA_CREDENTIALS_PATH", "sa_credentials.json")

# Column order in the sheet — must stay in sync with INVOICE_FIELDS + extras
COLUMNS = [
    "Vendor Name",        # A
    "Invoice Number",     # B
    "Invoice Date",       # C
    "Due Date",           # D
    "Payment Status",     # E  ← new
    "Line Items",         # F
    "Subtotal",           # G
    "GST Amount",         # H
    "Total Amount",       # I
    "Currency",           # J  ← new
    "Supplier ABN",       # K  ← new
    "Payment Terms",      # L
    "Line Items Summary", # M  ← new
    "Email Subject",      # N
    "Email Link",         # O
    "PDF Link",           # P  ← new
    "Date Processed",     # Q
]

# Map from column header → 0-based index (for formatting)
_COL_INDEX = {name: idx for idx, name in enumerate(COLUMNS)}

# Columns that should be formatted as numbers in Google Sheets
_CURRENCY_COLS = ["Subtotal", "GST Amount", "Total Amount"]

# gspread uses 1-based column indices for formatting
_CURRENCY_COLS_1BASED = [_COL_INDEX[c] + 1 for c in _CURRENCY_COLS]

# Columns for the Duplicates worksheet
_DUPLICATE_COLUMNS = [
    "Vendor Name",
    "Invoice Number",
    "Date Detected",
    "Email Subject",
    "Reason",
]

# #FF9999 as Sheets API RGB fractions (each channel 0.0–1.0)
_OVERDUE_ROW_RED = {"red": 1.0, "green": 0.6, "blue": 0.6}

# Date formats to try when parsing due_date for overdue check
_DUE_DATE_PARSE_FORMATS = [
    "%d/%m/%Y",  # primary AU format from invoice_extractor
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%y",
    "%m/%d/%Y",
]

# Internal key names from invoice_extractor.extract() → column header
_FIELD_TO_COLUMN = {
    "vendor_name":        "Vendor Name",
    "invoice_number":     "Invoice Number",
    "invoice_date":       "Invoice Date",
    "due_date":           "Due Date",
    "payment_status":     "Payment Status",
    "line_items":         "Line Items",
    "subtotal":           "Subtotal",
    "gst_amount":         "GST Amount",
    "total_amount":       "Total Amount",
    "currency":           "Currency",
    "supplier_abn":       "Supplier ABN",
    "payment_terms":      "Payment Terms",
    "line_items_summary": "Line Items Summary",
    "email_subject":      "Email Subject",
    "email_link":         "Email Link",
    "pdf_link":           "PDF Link",
    "date_processed":     "Date Processed",
}


class SheetsWriter:
    """Write invoice rows to a Google Sheet."""

    def __init__(self) -> None:
        sheet_id = os.environ.get("GOOGLE_SHEET_ID")
        if not sheet_id:
            raise EnvironmentError(
                "GOOGLE_SHEET_ID is not set. Add it to your .env file."
            )

        self._sheet_id = sheet_id
        self._worksheet = self._open_worksheet()

        # Ensure header row exists
        self._ensure_header()

    # ------------------------------------------------------------------
    # Auth & sheet access
    # ------------------------------------------------------------------

    def _open_worksheet(self) -> gspread.Worksheet:
        """Authenticate and return the first worksheet of the target spreadsheet."""
        if not os.path.exists(_SA_CREDENTIALS_PATH):
            raise FileNotFoundError(
                f"Service Account credentials not found at '{_SA_CREDENTIALS_PATH}'. "
                "Download them from Google Cloud Console and place in the project root "
                "(or set GOOGLE_SA_CREDENTIALS_PATH)."
            )

        creds = Credentials.from_service_account_file(_SA_CREDENTIALS_PATH, scopes=_SCOPES)
        gc = gspread.authorize(creds)

        spreadsheet = gc.open_by_key(self._sheet_id)
        worksheet = spreadsheet.sheet1  # Use the first sheet
        logger.info(
            "Opened Google Sheet %r (worksheet: %r).",
            spreadsheet.title,
            worksheet.title,
        )
        return worksheet

    # ------------------------------------------------------------------
    # Header management
    # ------------------------------------------------------------------

    def _ensure_header(self) -> None:
        """Write the header row in bold if row 1 is empty or missing."""
        try:
            first_row = self._worksheet.row_values(1)
        except Exception as exc:
            logger.warning("Could not read row 1 — assuming blank: %s", exc)
            first_row = []

        if first_row == COLUMNS:
            logger.debug("Header row already present.")
            return

        logger.info("Writing header row …")
        self._worksheet.update("A1", [COLUMNS])

        # Bold the header row using the Sheets batchUpdate API via gspread's
        # spreadsheet object
        spreadsheet = self._worksheet.spreadsheet
        sheet_id = self._worksheet.id

        requests = [
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": len(COLUMNS),
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "textFormat": {"bold": True},
                            "backgroundColor": {
                                "red": 0.85,
                                "green": 0.90,
                                "blue": 0.98,
                            },
                        }
                    },
                    "fields": "userEnteredFormat(textFormat,backgroundColor)",
                }
            }
        ]
        spreadsheet.batch_update({"requests": requests})
        logger.info("Header row written and formatted.")

    # ------------------------------------------------------------------
    # Duplicates worksheet
    # ------------------------------------------------------------------

    def _ensure_duplicates_sheet(self) -> gspread.Worksheet:
        """Return the 'Duplicates' worksheet, creating it with a bold header
        row if it does not already exist."""
        spreadsheet = self._worksheet.spreadsheet
        try:
            return spreadsheet.worksheet("Duplicates")
        except gspread.exceptions.WorksheetNotFound:
            pass

        logger.info("Creating 'Duplicates' worksheet …")
        ws = spreadsheet.add_worksheet(
            title="Duplicates",
            rows=1000,
            cols=len(_DUPLICATE_COLUMNS),
        )
        ws.update("A1", [_DUPLICATE_COLUMNS])

        requests = [
            {
                "repeatCell": {
                    "range": {
                        "sheetId": ws.id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": len(_DUPLICATE_COLUMNS),
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "textFormat": {"bold": True},
                            "backgroundColor": {
                                "red": 1.0,
                                "green": 0.90,
                                "blue": 0.80,
                            },
                        }
                    },
                    "fields": "userEnteredFormat(textFormat,backgroundColor)",
                }
            }
        ]
        spreadsheet.batch_update({"requests": requests})
        logger.info("'Duplicates' worksheet created.")
        return ws

    def _log_to_duplicates_sheet(self, invoice_data: dict[str, str]) -> None:
        """Append one row to the 'Duplicates' worksheet for a skipped invoice."""
        ws = self._ensure_duplicates_sheet()
        row = [
            invoice_data.get("vendor_name", ""),
            invoice_data.get("invoice_number", ""),
            date.today().strftime("%d/%m/%Y"),
            invoice_data.get("email_subject", ""),
            "Duplicate — already logged",
        ]
        ws.append_row(row, value_input_option="USER_ENTERED")
        logger.info(
            "Duplicate logged to 'Duplicates' sheet: invoice_number=%r vendor=%r.",
            invoice_data.get("invoice_number"),
            invoice_data.get("vendor_name"),
        )

    # ------------------------------------------------------------------
    # Duplicate detection
    # ------------------------------------------------------------------

    def _is_duplicate(self, invoice_number: str, vendor_name: str) -> bool:
        """Return True if the sheet already contains a row with the same
        Invoice Number AND Vendor Name (case-insensitive, whitespace-stripped).

        Fetches all current rows fresh each call so stale in-memory state can
        never cause a missed duplicate across multiple emails in one run.
        """
        vendor_col = _COL_INDEX["Vendor Name"]
        invoice_col = _COL_INDEX["Invoice Number"]

        needle_invoice = invoice_number.strip().lower()
        needle_vendor = vendor_name.strip().lower()

        all_rows = self._worksheet.get_all_values()
        for row in all_rows[1:]:  # skip header row
            existing_invoice = (
                row[invoice_col].strip().lower() if len(row) > invoice_col else ""
            )
            existing_vendor = (
                row[vendor_col].strip().lower() if len(row) > vendor_col else ""
            )
            if existing_invoice == needle_invoice and existing_vendor == needle_vendor:
                return True
        return False

    # ------------------------------------------------------------------
    # Row append
    # ------------------------------------------------------------------

    def append_invoice(self, invoice_data: dict[str, str]) -> bool:
        """Append *invoice_data* as a new row at the bottom of the sheet.

        Returns True if the row was written, False if it was skipped as a
        duplicate (same Invoice Number + Vendor Name already in the sheet).

        *invoice_data* must be the dict returned by InvoiceExtractor.extract()
        (already enriched with email_subject, email_link, and date_processed).

        Duplicate check is skipped when Invoice Number is blank, since blank
        numbers cannot be reliably compared.
        """
        invoice_number = invoice_data.get("invoice_number", "").strip()
        vendor_name = invoice_data.get("vendor_name", "").strip()

        if invoice_number and self._is_duplicate(invoice_number, vendor_name):
            logger.warning(
                "Duplicate invoice skipped — invoice_number=%r vendor=%r "
                "already exists in the sheet.",
                invoice_number,
                vendor_name,
            )
            self._log_to_duplicates_sheet(invoice_data)
            return False

        row = []
        for col in COLUMNS:
            # Reverse-map: find the field key for this column
            field_key = next(
                (k for k, v in _FIELD_TO_COLUMN.items() if v == col), None
            )
            value = invoice_data.get(field_key, "") if field_key else ""
            row.append(value)

        # Append the row
        self._worksheet.append_row(row, value_input_option="USER_ENTERED")
        logger.debug("Appended row: %s", row)

        # Apply number format to currency cells in the new row
        self._format_currency_in_last_row()

        # Highlight the row red if the invoice is overdue
        self._highlight_overdue_row(invoice_data.get("due_date", ""))
        return True

    def _parse_due_date(self, value: str):
        """Parse *value* into a date object, trying AU format first then
        fallbacks. Returns None if blank or unparseable."""
        if not value or not value.strip():
            return None
        for fmt in _DUE_DATE_PARSE_FORMATS:
            try:
                return datetime.strptime(value.strip(), fmt).date()
            except ValueError:
                continue
        logger.warning(
            "Could not parse due_date %r for overdue check — skipping highlight.",
            value.strip(),
        )
        return None

    def _highlight_overdue_row(self, due_date_str: str) -> None:
        """Highlight the last row red (#FF9999) if due_date_str is a date in
        the past. Non-fatal — a bad date or API error only logs a warning."""
        try:
            due = self._parse_due_date(due_date_str)
            if due is None or due >= date.today():
                return

            last_row = len(self._worksheet.get_all_values())
            spreadsheet = self._worksheet.spreadsheet
            sheet_id = self._worksheet.id

            spreadsheet.batch_update(
                {
                    "requests": [
                        {
                            "repeatCell": {
                                "range": {
                                    "sheetId": sheet_id,
                                    "startRowIndex": last_row - 1,
                                    "endRowIndex": last_row,
                                    "startColumnIndex": 0,
                                    "endColumnIndex": len(COLUMNS),
                                },
                                "cell": {
                                    "userEnteredFormat": {
                                        "backgroundColor": _OVERDUE_ROW_RED
                                    }
                                },
                                "fields": "userEnteredFormat.backgroundColor",
                            }
                        }
                    ]
                }
            )
            logger.info(
                "Overdue row highlighted (due_date=%r, row %d).",
                due_date_str,
                last_row,
            )
        except Exception as exc:
            logger.warning("Could not apply overdue highlight: %s", exc)

    def _format_currency_in_last_row(self) -> None:
        """Apply a number format to the currency columns in the last data row."""
        try:
            last_row = len(self._worksheet.get_all_values())
            spreadsheet = self._worksheet.spreadsheet
            sheet_id = self._worksheet.id

            requests = []
            for col_1based in _CURRENCY_COLS_1BASED:
                requests.append(
                    {
                        "repeatCell": {
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": last_row - 1,
                                "endRowIndex": last_row,
                                "startColumnIndex": col_1based - 1,
                                "endColumnIndex": col_1based,
                            },
                            "cell": {
                                "userEnteredFormat": {
                                    "numberFormat": {
                                        "type": "NUMBER",
                                        "pattern": "#,##0.00",
                                    }
                                }
                            },
                            "fields": "userEnteredFormat.numberFormat",
                        }
                    }
                )

            if requests:
                spreadsheet.batch_update({"requests": requests})
        except Exception as exc:
            # Non-fatal — row is written, formatting failure should not block
            logger.warning("Could not apply currency format to last row: %s", exc)
