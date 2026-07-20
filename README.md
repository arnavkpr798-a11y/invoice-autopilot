# Invoice Autopilot

An autonomous agent that watches a Gmail inbox, identifies invoice emails, extracts structured data from PDF attachments using Claude, and writes it to a Google Sheet — continuously, with no manual triggers.

Built to solve a real problem: manual invoice data entry is slow, error-prone, and universally disliked. This runs in the background and eliminates it.

---

## What it does

Every 5 minutes the agent:

1. Scans the connected Gmail inbox for unread emails with PDF attachments
2. Identifies which are invoices (subject-line keyword matching)
3. Sends each PDF to the Claude API as a native document block for extraction
4. Writes 16 structured fields to a Google Sheet, one column each
5. Flags overdue invoices by highlighting the row red
6. Detects duplicates, logs them to a separate tab, and emails a notification
7. Marks the email as read and files it under a "Processed Invoices" label

### Fields extracted

| Field | Notes |
|---|---|
| Vendor Name | |
| Invoice Number | Used for duplicate detection |
| Invoice Date | Normalised to DD/MM/YYYY |
| Due Date | Inferred from payment terms if not explicit |
| Payment Status | Paid / Unpaid / Unknown, inferred from document content |
| Line Items | Full breakdown |
| Line Items Summary | 5–8 word plain-English summary |
| Subtotal / GST / Total | |
| Currency | Detected from symbols or supplier country |
| Supplier ABN | Australian Business Number, formatted |
| Payment Terms | |
| Email Subject | |
| Email Link | Direct link back to the source email in Gmail |
| PDF Link | Link to the archived PDF in Google Drive |
| Date Processed | |

---

## Architecture

```
main.py               Scheduler loop, orchestration, credential bootstrap
gmail_client.py       Gmail OAuth, inbox scanning, attachment download, labelling
invoice_extractor.py  Claude API calls, prompt, JSON parsing, date normalisation
sheets_writer.py      Sheets auth, header management, row writes, formatting,
                      duplicate detection, overdue highlighting
drive_uploader.py     PDF archival to Google Drive
```

### Design decisions

**Native PDF understanding over client-side parsing.** PDFs are sent to Claude as base64 `document` blocks rather than being text-extracted first. This preserves layout information that matters for table-heavy invoices, and handles scanned documents that plain text extraction would fail on.

**Streaming API calls.** `client.messages.stream()` with `.get_final_message()` avoids HTTP timeouts on larger PDFs.

**Per-email error isolation.** A failure on one email is caught, logged, and skipped. The agent never crashes mid-run because of one malformed invoice.

**Credentials from environment variables.** For cloud deployment, credential JSON files are base64-encoded into environment variables and reconstructed on startup. This keeps secrets out of the repository and out of the container image.

**Duplicate detection before write.** The sheet is read fresh on each write rather than cached, so a duplicate appearing twice within a single scan is still caught. Comparison is case-insensitive and whitespace-tolerant on Invoice Number + Vendor Name.

---

## Setup

Requires Python 3.9+, a Google Cloud project, and an Anthropic API key.

See [SETUP.md](SETUP.md) for the full walkthrough. In brief:

```bash
git clone https://github.com/arnavkpr798-a11y/invoice-autopilot.git
cd invoice-autopilot
pip3 install -r requirements.txt
cp .env.example .env
# fill in ANTHROPIC_API_KEY and GOOGLE_SHEET_ID
python3 main.py
```

First run opens a browser for Google OAuth consent. After that it runs unattended.

### Google Cloud requirements

- Gmail API enabled
- Google Sheets API enabled
- Google Drive API enabled (for PDF archival)
- OAuth 2.0 Desktop client → `credentials.json`
- Service Account with JSON key → `sa_credentials.json` (for Sheets access)
- Target sheet shared with the service account email as Editor

---

## Deployment

Designed to run on any container host. Deployed and tested on Railway.

Set these environment variables:

| Variable | Value |
|---|---|
| `ANTHROPIC_API_KEY` | Your Anthropic API key |
| `GOOGLE_SHEET_ID` | The ID from your sheet's URL |
| `SA_CREDENTIALS_B64` | `base64 -i sa_credentials.json \| tr -d '\n'` |
| `GMAIL_CREDENTIALS_B64` | `base64 -i credentials.json \| tr -d '\n'` |
| `GMAIL_TOKEN_B64` | `base64 -i token.json \| tr -d '\n'` |

The token must be generated locally first via the OAuth flow, then encoded.

---

## Limitations

Being upfront about what this doesn't do:

- **Subject-line detection only.** Invoices with unrelated subject lines are missed. A dedicated forwarding address would be more robust.
- **No confidence scoring.** Extractions are written without any uncertainty flag. A misread total goes into the sheet silently.
- **Unread emails only.** Anything already marked read is skipped.
- **No accounting integration.** Google Sheets is the only output. Xero/QuickBooks sync is the obvious next step.
- **No approval workflow.** Data is written directly with no human-in-the-loop step.
- **Service accounts have no Drive storage quota** — PDF archival requires OAuth-delegated Drive access rather than service account credentials.

---

## Security notes

- All credential files are gitignored. Never commit `.env`, `credentials.json`, `sa_credentials.json`, or `token.json`.
- The Gmail OAuth scope used is `gmail.modify` — read and label access only. No send permission is required for core functionality.
- Users can revoke the agent's access at any time from [Google Account permissions](https://myaccount.google.com/permissions).
- If deploying for a third party, generate a separate Google Cloud project and service account per user. Do not share credentials across deployments.

---

## Cost

- **Anthropic API:** a few cents per invoice processed
- **Hosting:** ~$5/month on a minimal container host

---

## License

MIT — see [LICENSE](LICENSE).
