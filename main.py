"""
main.py — Invoice Automation Agent entry point.

Runs a scheduler loop every 5 minutes that:
  1. Scans Gmail for unread emails with PDF attachments
  2. Identifies invoices by keyword matching
  3. Extracts invoice data via the Claude API
  4. Writes each invoice as a new row in Google Sheets
  5. Marks processed emails as read and moves them to "Processed Invoices"
"""

import base64
import logging
import os
import sys
import time
import schedule

from drive_uploader import DriveUploader
from gmail_client import GmailClient
from invoice_extractor import InvoiceExtractor
from sheets_writer import SheetsWriter

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.FileHandler("agent.log"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("main")


# ---------------------------------------------------------------------------
# Railway credential bootstrap
# ---------------------------------------------------------------------------

def bootstrap_credentials() -> None:
    """Decode base64 credentials from environment variables and write them to
    the expected JSON files in the current directory.

    On Railway (and similar cloud platforms) you cannot upload files directly,
    so each credential file is stored as a base64-encoded environment variable:

      SA_CREDENTIALS_B64   → sa_credentials.json   (Google Service Account)
      GMAIL_CREDENTIALS_B64 → credentials.json      (Gmail OAuth client secrets)
      GMAIL_TOKEN_B64       → token.json             (Gmail OAuth token)

    The function is a no-op for any variable that is not set, so local
    development (where the files already exist on disk) is unaffected.
    """
    mappings = [
        ("SA_CREDENTIALS_B64",    "sa_credentials.json"),
        ("GMAIL_CREDENTIALS_B64", "credentials.json"),
        ("GMAIL_TOKEN_B64",       "token.json"),
        ("DRIVE_TOKEN_B64",       "drive_token.json"),
    ]

    for env_var, filename in mappings:
        encoded = os.environ.get(env_var)
        if not encoded:
            continue
        try:
            decoded = base64.b64decode(encoded)
            with open(filename, "wb") as fh:
                fh.write(decoded)
            logger.info("Wrote %s from environment variable %s.", filename, env_var)
        except Exception as exc:
            logger.error(
                "Failed to decode/write %s from %s: %s",
                filename, env_var, exc, exc_info=True,
            )
            sys.exit(1)


def process_invoices() -> None:
    """Core job: scan inbox, extract invoices, write to sheet."""
    logger.info("=== Starting invoice scan ===")

    try:
        gmail = GmailClient()
        extractor = InvoiceExtractor()
        writer = SheetsWriter()
    except Exception as exc:
        logger.error("Failed to initialise clients: %s", exc, exc_info=True)
        return

    # Drive uploader is optional — a misconfigured SA won't stop processing
    try:
        drive = DriveUploader()
    except Exception as exc:
        logger.warning(
            "DriveUploader could not be initialised — PDFs will not be archived: %s", exc
        )
        drive = None

    # Ensure the "Processed Invoices" label exists (creates it if absent)
    try:
        gmail.ensure_label("Processed Invoices")
    except Exception as exc:
        logger.error("Could not ensure Gmail label: %s", exc, exc_info=True)
        return

    # Fetch unread emails that have PDF attachments
    try:
        messages = gmail.fetch_invoice_candidates()
    except Exception as exc:
        logger.error("Failed to fetch emails: %s", exc, exc_info=True)
        return

    if not messages:
        logger.info("No unread invoice emails found.")
        return

    logger.info("Found %d candidate email(s).", len(messages))

    for msg in messages:
        email_id = msg["id"]
        subject = msg.get("subject", "(no subject)")
        logger.info("Processing email id=%s subject=%r", email_id, subject)

        try:
            # Download each PDF attachment in this email
            attachments = gmail.download_attachments(email_id)
        except Exception as exc:
            logger.error(
                "Could not download attachments for email %s: %s",
                email_id, exc, exc_info=True,
            )
            continue

        if not attachments:
            logger.warning("Email %s had no downloadable PDF attachments — skipping.", email_id)
            continue

        processed_any = False
        for attachment_name, pdf_bytes in attachments:
            logger.info("  Extracting invoice data from %r …", attachment_name)
            try:
                invoice_data = extractor.extract(pdf_bytes)
            except Exception as exc:
                logger.error(
                    "  Extraction failed for %r in email %s: %s",
                    attachment_name, email_id, exc, exc_info=True,
                )
                continue  # Try next attachment; don't crash

            # Enrich with metadata from the email itself
            invoice_data["email_subject"] = subject
            invoice_data["email_link"] = (
                f"https://mail.google.com/mail/u/0/#inbox/{email_id}"
            )

            # Upload PDF to Drive (non-fatal — failure just leaves pdf_link blank)
            pdf_link = ""
            if drive is not None:
                try:
                    pdf_link = drive.upload_pdf(attachment_name, pdf_bytes)
                except Exception as exc:
                    logger.warning(
                        "  Drive upload failed for %r — continuing without PDF link: %s",
                        attachment_name, exc,
                    )
            invoice_data["pdf_link"] = pdf_link

            logger.info("  Extracted: %s", invoice_data)

            try:
                written = writer.append_invoice(invoice_data)
                if written:
                    logger.info("  Written to Google Sheet.")
                else:
                    try:
                        gmail.send_duplicate_notification(
                            vendor_name=invoice_data.get("vendor_name", ""),
                            invoice_number=invoice_data.get("invoice_number", ""),
                            email_subject=subject,
                            date_detected=invoice_data.get("date_processed", ""),
                        )
                    except Exception as notify_exc:
                        logger.warning(
                            "  Could not send duplicate notification email: %s",
                            notify_exc,
                        )
            except Exception as exc:
                logger.error(
                    "  Sheet write failed for %r in email %s: %s",
                    attachment_name, email_id, exc, exc_info=True,
                )
                continue

            # Mark as processed whether the row was written or skipped as a
            # duplicate — either way the email should be moved out of the inbox.
            processed_any = True

        if processed_any:
            try:
                gmail.mark_as_read(email_id)
                gmail.move_to_label(email_id, "Processed Invoices")
                logger.info("  Email %s marked as read and moved.", email_id)
            except Exception as exc:
                logger.error(
                    "  Could not mark/move email %s: %s",
                    email_id, exc, exc_info=True,
                )

    logger.info("=== Invoice scan complete ===")


def main() -> None:
    logger.info("Invoice Automation Agent starting …")

    # Reconstruct credential files from base64 env vars (Railway / cloud deploys)
    bootstrap_credentials()

    # Run immediately on startup, then every 5 minutes
    process_invoices()

    schedule.every(5).minutes.do(process_invoices)
    logger.info("Scheduler active — polling every 5 minutes. Press Ctrl+C to stop.")

    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    main()
