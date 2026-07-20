"""
gmail_client.py — All Gmail API logic.

Responsibilities:
  - OAuth 2.0 authentication (stores token in token.json)
  - Fetching unread emails that look like invoices (keyword + PDF check)
  - Downloading PDF attachments
  - Marking emails as read
  - Moving emails to a Gmail label ("Processed Invoices")
  - Creating the label if it doesn't exist
"""

import base64
import email.mime.text
import logging
import os
import re
from typing import Any, Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

# Gmail OAuth scopes required
_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",  # read, send, label, mark
]

# Keywords that indicate an email / attachment is an invoice
_INVOICE_KEYWORDS = [
    "invoice",
    "tax invoice",
    "receipt",
    "bill",
    "statement",
    "remittance",
]

# Paths for OAuth credential files
_CREDENTIALS_PATH = os.environ.get("GMAIL_CREDENTIALS_PATH", "credentials.json")
_TOKEN_PATH = os.environ.get("GMAIL_TOKEN_PATH", "token.json")


def _keyword_hit(text: str) -> bool:
    """Return True if any invoice keyword appears in text (case-insensitive)."""
    lower = text.lower()
    return any(kw in lower for kw in _INVOICE_KEYWORDS)


class GmailClient:
    """Thin wrapper around the Gmail REST API."""

    def __init__(self) -> None:
        self._service = self._authenticate()
        self._label_cache: dict[str, str] = {}  # name → id

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def _authenticate(self):
        """Run the OAuth flow (or refresh an existing token) and return a
        google-api service object."""
        creds: Optional[Credentials] = None

        if os.path.exists(_TOKEN_PATH):
            creds = Credentials.from_authorized_user_file(_TOKEN_PATH, _SCOPES)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                logger.info("Refreshing expired Gmail OAuth token …")
                creds.refresh(Request())
            else:
                logger.info(
                    "No valid token found — launching OAuth consent flow. "
                    "A browser window will open."
                )
                if not os.path.exists(_CREDENTIALS_PATH):
                    raise FileNotFoundError(
                        f"Gmail OAuth credentials file not found at '{_CREDENTIALS_PATH}'. "
                        "Download it from Google Cloud Console and place it in the project root "
                        "(or set GMAIL_CREDENTIALS_PATH)."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(_CREDENTIALS_PATH, _SCOPES)
                creds = flow.run_local_server(port=0)

            # Persist token so we don't re-auth every run
            with open(_TOKEN_PATH, "w") as fh:
                fh.write(creds.to_json())
            logger.info("Token saved to %s.", _TOKEN_PATH)

        service = build("gmail", "v1", credentials=creds)
        logger.info("Gmail API authenticated.")
        return service

    # ------------------------------------------------------------------
    # Label management
    # ------------------------------------------------------------------

    def ensure_label(self, name: str) -> str:
        """Return the label ID for *name*, creating it if necessary."""
        label_id = self._get_label_id(name)
        if label_id:
            return label_id

        logger.info("Creating Gmail label %r …", name)
        body = {
            "name": name,
            "messageListVisibility": "show",
            "labelListVisibility": "labelShow",
        }
        result = self._service.users().labels().create(userId="me", body=body).execute()
        label_id = result["id"]
        self._label_cache[name] = label_id
        logger.info("Label %r created with id=%s.", name, label_id)
        return label_id

    def _get_label_id(self, name: str) -> Optional[str]:
        """Return the label ID for *name* if it exists, else None."""
        if name in self._label_cache:
            return self._label_cache[name]

        result = self._service.users().labels().list(userId="me").execute()
        for label in result.get("labels", []):
            self._label_cache[label["name"]] = label["id"]

        return self._label_cache.get(name)

    # ------------------------------------------------------------------
    # Fetching emails
    # ------------------------------------------------------------------

    def fetch_invoice_candidates(self) -> list[dict[str, Any]]:
        """Return a list of message dicts for unread emails that appear to be
        invoices (keyword in subject/body AND at least one PDF attachment).

        Each dict has:
          id        — Gmail message id
          subject   — decoded subject line
        """
        # Search for unread messages that have attachments
        query = "is:unread has:attachment"
        logger.debug("Gmail search query: %r", query)

        try:
            resp = (
                self._service.users()
                .messages()
                .list(userId="me", q=query, maxResults=50)
                .execute()
            )
        except HttpError as exc:
            logger.error("Gmail list error: %s", exc)
            raise

        raw_messages = resp.get("messages", [])
        candidates = []

        for m in raw_messages:
            msg_id = m["id"]
            try:
                full = (
                    self._service.users()
                    .messages()
                    .get(userId="me", id=msg_id, format="full")
                    .execute()
                )
            except HttpError as exc:
                logger.warning("Could not fetch message %s: %s", msg_id, exc)
                continue

            subject = self._extract_header(full, "Subject") or ""
            snippet = full.get("snippet", "")
            body_text = self._extract_body_text(full)

            has_pdf = self._has_pdf_attachment(full)
            if not has_pdf:
                logger.debug("Email %s has no PDF attachment — skipping.", msg_id)
                continue

            searchable = " ".join([subject, snippet, body_text])
            if not _keyword_hit(searchable):
                logger.debug(
                    "Email %s (subject=%r) has no invoice keywords — skipping.",
                    msg_id, subject,
                )
                continue

            candidates.append({"id": msg_id, "subject": subject, "email_id": msg_id})

        return candidates

    # ------------------------------------------------------------------
    # Attachment download
    # ------------------------------------------------------------------

    def download_attachments(self, message_id: str) -> list[tuple[str, bytes]]:
        """Return a list of (filename, bytes) for every PDF attachment in the
        given message."""
        full = (
            self._service.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )

        results: list[tuple[str, bytes]] = []
        self._collect_pdf_attachments(full["payload"], message_id, results)
        return results

    def _collect_pdf_attachments(
        self,
        payload: dict,
        message_id: str,
        out: list[tuple[str, bytes]],
    ) -> None:
        """Recursively walk MIME parts, downloading PDF attachments."""
        mime_type = payload.get("mimeType", "")
        filename = payload.get("filename", "")
        body = payload.get("body", {})

        is_pdf = mime_type == "application/pdf" or (
            filename.lower().endswith(".pdf")
        )

        if is_pdf and filename:
            attachment_id = body.get("attachmentId")
            if attachment_id:
                att = (
                    self._service.users()
                    .messages()
                    .attachments()
                    .get(userId="me", messageId=message_id, id=attachment_id)
                    .execute()
                )
                data = att.get("data", "")
                pdf_bytes = base64.urlsafe_b64decode(data + "==")
                out.append((filename, pdf_bytes))
                logger.debug("Downloaded attachment %r (%d bytes).", filename, len(pdf_bytes))
            elif body.get("data"):
                pdf_bytes = base64.urlsafe_b64decode(body["data"] + "==")
                out.append((filename, pdf_bytes))

        for part in payload.get("parts", []):
            self._collect_pdf_attachments(part, message_id, out)

    # ------------------------------------------------------------------
    # Marking / labelling
    # ------------------------------------------------------------------

    def mark_as_read(self, message_id: str) -> None:
        """Remove the UNREAD label from a message."""
        self._service.users().messages().modify(
            userId="me",
            id=message_id,
            body={"removeLabelIds": ["UNREAD"]},
        ).execute()

    def move_to_label(self, message_id: str, label_name: str) -> None:
        """Add *label_name* to the message and remove it from INBOX."""
        label_id = self._get_label_id(label_name)
        if not label_id:
            label_id = self.ensure_label(label_name)

        self._service.users().messages().modify(
            userId="me",
            id=message_id,
            body={
                "addLabelIds": [label_id],
                "removeLabelIds": ["INBOX"],
            },
        ).execute()

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------

    def get_authenticated_address(self) -> str:
        """Return the email address of the authenticated Gmail account."""
        profile = self._service.users().getProfile(userId="me").execute()
        return profile["emailAddress"]

    def send_duplicate_notification(
        self,
        vendor_name: str,
        invoice_number: str,
        email_subject: str,
        date_detected: str,
    ) -> None:
        """Send an email notification to the authenticated account when a
        duplicate invoice is detected.

        Uses the already-authenticated Gmail service — no extra libraries.
        The ``gmail.modify`` scope used for reading includes send permission.
        """
        recipient = self.get_authenticated_address()

        subject = f"Duplicate Invoice Detected — {vendor_name}"

        body = (
            "This is an automated notification from your Invoice Automation Agent.\n\n"
            "A duplicate invoice was detected and was NOT added to your Google Sheet "
            "to avoid double entry.\n\n"
            "Details\n"
            "-------\n"
            f"  Vendor:          {vendor_name}\n"
            f"  Invoice Number:  {invoice_number}\n"
            f"  Email Subject:   {email_subject}\n"
            f"  Date Detected:   {date_detected}\n\n"
            "An entry with the same Invoice Number and Vendor Name already exists "
            "in your Google Sheet. The duplicate has been recorded in the "
            "'Duplicates' tab for your reference.\n\n"
            "No action is required unless you believe this invoice should be "
            "logged as a separate entry.\n\n"
            "— Invoice Automation Agent"
        )

        msg = email.mime.text.MIMEText(body, "plain")
        msg["To"] = recipient
        msg["From"] = recipient
        msg["Subject"] = subject

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        self._service.users().messages().send(
            userId="me",
            body={"raw": raw},
        ).execute()

        logger.info(
            "Duplicate notification email sent to %s for invoice_number=%r vendor=%r.",
            recipient,
            invoice_number,
            vendor_name,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_header(message: dict, name: str) -> Optional[str]:
        """Return the value of a named header, or None."""
        headers = message.get("payload", {}).get("headers", [])
        for h in headers:
            if h.get("name", "").lower() == name.lower():
                return h.get("value")
        return None

    @staticmethod
    def _extract_body_text(message: dict) -> str:
        """Best-effort extraction of plain-text body for keyword scanning."""
        def _walk(payload: dict) -> str:
            mime = payload.get("mimeType", "")
            body_data = payload.get("body", {}).get("data", "")
            parts = payload.get("parts", [])

            if mime == "text/plain" and body_data:
                try:
                    return base64.urlsafe_b64decode(body_data + "==").decode(
                        "utf-8", errors="replace"
                    )
                except Exception:
                    return ""

            return " ".join(_walk(p) for p in parts)

        return _walk(message.get("payload", {}))

    @staticmethod
    def _has_pdf_attachment(message: dict) -> bool:
        """Return True if the message payload tree contains at least one PDF."""
        def _walk(payload: dict) -> bool:
            mime = payload.get("mimeType", "")
            fname = payload.get("filename", "")
            if mime == "application/pdf" or fname.lower().endswith(".pdf"):
                return True
            return any(_walk(p) for p in payload.get("parts", []))

        return _walk(message.get("payload", {}))
