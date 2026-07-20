"""
drive_uploader.py — Google Drive PDF storage via user OAuth credentials.

Responsibilities:
  - Authenticate using the same OAuth client secrets as gmail_client
    (credentials.json / token stored in drive_token.json)
  - Files are uploaded to the authenticated user's own Google Drive storage,
    which carries the user's full quota — not the service account's zero quota.
  - Find or create an annual folder named 'Invoice Autopilot — YYYY'
  - Upload invoice PDFs to that folder
  - Make each uploaded file viewable by anyone with the link
  - Return the shareable Drive URL for storage in Google Sheets

Auth note:
  A separate token file (drive_token.json) is used so the Drive OAuth token
  (which requires the 'drive' scope) never overwrites the Gmail token
  (which uses the narrower 'gmail.modify' scope). Both tokens are derived
  from the same credentials.json OAuth client secrets.

Railway / cloud deployment:
  Encode drive_token.json as base64 and set DRIVE_TOKEN_B64 in Railway env
  vars. main.py's bootstrap_credentials() will write it to disk on startup,
  exactly the same way GMAIL_TOKEN_B64 is handled for Gmail.
"""

import io
import logging
import os
from datetime import date
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

logger = logging.getLogger(__name__)

# OAuth client secrets — shared with GmailClient (same Desktop app registration)
_CREDENTIALS_PATH = os.environ.get("GMAIL_CREDENTIALS_PATH", "credentials.json")

# Drive token is stored separately so it doesn't overwrite the Gmail token
_DRIVE_TOKEN_PATH = os.environ.get("DRIVE_TOKEN_PATH", "drive_token.json")

# Drive scope — grants access to the user's full Drive (needed for folder search
# across runs and for setting "anyone with link" sharing permissions)
_SCOPES = ["https://www.googleapis.com/auth/drive"]

# Base name for the annual invoice folder
_FOLDER_BASE = "Invoice Autopilot"


class DriveUploader:
    """Upload invoice PDFs to the user's Google Drive using OAuth credentials."""

    def __init__(self) -> None:
        self._service = self._authenticate()
        self._folder_cache: dict[int, str] = {}  # year → Drive folder id
        logger.info("DriveUploader initialised.")

    # ------------------------------------------------------------------
    # Authentication — mirrors the pattern used by GmailClient exactly
    # ------------------------------------------------------------------

    def _authenticate(self):
        """Load or refresh the Drive OAuth token and return a Drive v3 service.

        On first run (no drive_token.json) this opens a browser consent screen
        and saves the token for future runs. Subsequent runs silently refresh.
        """
        creds: Optional[Credentials] = None

        if os.path.exists(_DRIVE_TOKEN_PATH):
            creds = Credentials.from_authorized_user_file(_DRIVE_TOKEN_PATH, _SCOPES)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                logger.info("Refreshing expired Drive OAuth token …")
                creds.refresh(Request())
            else:
                logger.info(
                    "No valid Drive token found — launching OAuth consent flow. "
                    "A browser window will open."
                )
                if not os.path.exists(_CREDENTIALS_PATH):
                    raise FileNotFoundError(
                        f"OAuth credentials file not found at '{_CREDENTIALS_PATH}'. "
                        "Download it from Google Cloud Console and place it in the project "
                        "root (or set GMAIL_CREDENTIALS_PATH). This file is shared with "
                        "the Gmail client."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(_CREDENTIALS_PATH, _SCOPES)
                creds = flow.run_local_server(port=0)

            # Persist token so future runs skip the browser flow
            with open(_DRIVE_TOKEN_PATH, "w") as fh:
                fh.write(creds.to_json())
            logger.info("Drive token saved to %s.", _DRIVE_TOKEN_PATH)

        service = build("drive", "v3", credentials=creds)
        logger.info("Drive API authenticated.")
        return service

    # ------------------------------------------------------------------
    # Folder management
    # ------------------------------------------------------------------

    def _ensure_folder(self, year: int) -> str:
        """Return the Drive folder ID for 'Invoice Autopilot — YYYY', creating
        it if it does not already exist."""
        if year in self._folder_cache:
            return self._folder_cache[year]

        folder_name = f"{_FOLDER_BASE} \u2014 {year}"  # em dash: —

        # Search the user's Drive for an existing folder with this exact name
        query = (
            f"name='{folder_name}' "
            "and mimeType='application/vnd.google-apps.folder' "
            "and trashed=false"
        )
        resp = (
            self._service.files()
            .list(q=query, fields="files(id, name)", spaces="drive")
            .execute()
        )
        files = resp.get("files", [])

        if files:
            folder_id = files[0]["id"]
            logger.debug("Found existing Drive folder %r (id=%s).", folder_name, folder_id)
        else:
            logger.info("Creating Drive folder %r …", folder_name)
            folder = (
                self._service.files()
                .create(
                    body={
                        "name": folder_name,
                        "mimeType": "application/vnd.google-apps.folder",
                    },
                    fields="id",
                )
                .execute()
            )
            folder_id = folder["id"]
            logger.info("Drive folder %r created (id=%s).", folder_name, folder_id)

        self._folder_cache[year] = folder_id
        return folder_id

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------

    def upload_pdf(self, filename: str, pdf_bytes: bytes) -> str:
        """Upload *pdf_bytes* to the current-year Drive folder.

        Makes the file viewable by anyone with the link and returns the
        shareable URL (https://drive.google.com/file/d/{id}/view).

        Raises:
            googleapiclient.errors.HttpError — on API failures (let caller handle).
        """
        year = date.today().year
        folder_id = self._ensure_folder(year)

        media = MediaIoBaseUpload(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            resumable=False,
        )

        logger.info("Uploading %r (%.1f KB) to Drive …", filename, len(pdf_bytes) / 1024)
        uploaded = (
            self._service.files()
            .create(
                body={"name": filename, "parents": [folder_id]},
                media_body=media,
                fields="id",
            )
            .execute()
        )
        file_id = uploaded["id"]

        # Grant "anyone with the link can view" permission
        self._service.permissions().create(
            fileId=file_id,
            body={"type": "anyone", "role": "reader"},
        ).execute()

        url = f"https://drive.google.com/file/d/{file_id}/view"
        logger.info("Uploaded %r → %s", filename, url)
        return url
