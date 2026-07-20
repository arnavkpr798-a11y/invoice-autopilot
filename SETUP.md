# Invoice Automation Agent — Setup Guide

This document walks you through every step needed to get the agent running
from scratch.

---

## Prerequisites

- Python 3.11 or higher
- A Google account (Gmail inbox you own)
- An Anthropic API account with access to Claude Opus

---

## Step 1 — Install Python dependencies

```bash
cd "Agent test"
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## Step 2 — Create the `.env` file

```bash
cp .env.example .env
```

Open `.env` in a text editor and fill in:

| Variable | Where to find it |
|---|---|
| `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com/) → API Keys |
| `GOOGLE_SHEET_ID` | The long ID in your Google Sheet URL |

---

## Step 3 — Gmail API credentials (OAuth 2.0)

The agent reads your Gmail inbox on your behalf, so it needs an OAuth client.

### 3a — Enable the Gmail API

1. Go to [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (or select an existing one).
3. Navigate to **APIs & Services → Library**.
4. Search for **Gmail API** and click **Enable**.

### 3b — Create an OAuth 2.0 Client ID

1. Go to **APIs & Services → Credentials**.
2. Click **Create Credentials → OAuth client ID**.
3. Application type: **Desktop app**.
4. Give it a name (e.g. `Invoice Agent`).
5. Click **Create**, then **Download JSON**.
6. Rename the downloaded file to `credentials.json` and place it in the
   project root (next to `main.py`).

### 3c — Configure the OAuth consent screen

1. Go to **APIs & Services → OAuth consent screen**.
2. Choose **External** (or Internal if you have a Workspace account).
3. Fill in the required App name and support email.
4. Under **Scopes**, add: `https://www.googleapis.com/auth/gmail.modify`.
5. Add your Gmail address as a **Test user**.
6. Save.

### 3d — First-run authorisation

The first time you run `main.py`, a browser window will open asking you to
log in and grant the agent permission to read and modify your Gmail. After
you approve, a `token.json` file is saved locally — subsequent runs reuse it.

> **Security note:** `token.json` contains your OAuth refresh token. Keep it
> private and never commit it to version control. Add it to `.gitignore`:
> ```
> .env
> token.json
> ```

---

## Step 4 — Google Sheets API credentials (Service Account)

The agent writes to a Google Sheet using a Service Account (no browser popup
required for Sheets).

### 4a — Enable the Sheets and Drive APIs

1. In the same Google Cloud project, go to **APIs & Services → Library**.
2. Enable **Google Sheets API**.
3. Enable **Google Drive API**.

### 4b — Create a Service Account

1. Go to **APIs & Services → Credentials**.
2. Click **Create Credentials → Service account**.
3. Give it a name (e.g. `invoice-sheets-writer`).
4. Role: **Editor** (or a custom role with Sheets read/write).
5. Click **Done**.

### 4c — Download the Service Account key

1. Click on the service account you just created.
2. Go to the **Keys** tab.
3. Click **Add Key → Create new key → JSON**.
4. Save the downloaded file as `sa_credentials.json` in the project root.

### 4d — Share the Google Sheet with the Service Account

1. Open (or create) the Google Sheet you want the agent to write to.
2. Copy the **Service Account email** from the Google Cloud Console
   (it looks like `invoice-sheets-writer@project-id.iam.gserviceaccount.com`).
3. In the Google Sheet, click **Share**, paste the service account email,
   and give it **Editor** access.
4. Copy the Sheet ID from the URL and paste it into your `.env` file as
   `GOOGLE_SHEET_ID`.

---

## Step 5 — Run the agent

```bash
source .venv/bin/activate   # if not already active
python main.py
```

On first run you will see a browser window for Gmail OAuth authorisation.
After approving, the agent will:

1. Scan your inbox immediately.
2. Then re-scan every 5 minutes.
3. Write all activity to `agent.log`.

To run it in the background (Linux/macOS):

```bash
nohup python main.py > /dev/null 2>&1 &
```

---

## File overview

| File | Purpose |
|---|---|
| `main.py` | Entry point — scheduler loop |
| `gmail_client.py` | Gmail API: auth, fetch, download, label |
| `invoice_extractor.py` | Claude API: PDF → JSON extraction |
| `sheets_writer.py` | Google Sheets: header + row append |
| `credentials.json` | Gmail OAuth client secrets *(you supply)* |
| `sa_credentials.json` | Sheets Service Account key *(you supply)* |
| `token.json` | Gmail OAuth token *(auto-created on first run)* |
| `.env` | Environment variables *(you create from .env.example)* |
| `agent.log` | Runtime log *(auto-created)* |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `FileNotFoundError: credentials.json` | Download OAuth client JSON from Cloud Console (Step 3b) |
| `FileNotFoundError: sa_credentials.json` | Download Service Account JSON (Step 4c) |
| `EnvironmentError: ANTHROPIC_API_KEY is not set` | Add the key to your `.env` file |
| `EnvironmentError: GOOGLE_SHEET_ID is not set` | Add the Sheet ID to your `.env` file |
| Sheet not found / 403 error | Share the Sheet with the Service Account email (Step 4d) |
| No emails processed | Check `agent.log`; confirm emails have PDF attachments and invoice keywords |
| Token expired | Delete `token.json` and re-run — a new browser flow will start |
