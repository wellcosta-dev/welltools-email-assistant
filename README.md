# welltools-dev / welltools-email-assistant

> Kostyál Árpád — [wellcosta.dev](https://wellcosta.dev)

A Flask app that syncs your inbox over IMAP, learns your reply style from your sent mail, and drafts AI reply suggestions for you to review and accept.

## How it works

1. Copy [.env.example](.env.example) to `.env` and fill in your own IMAP and Anthropic credentials (or enter them in the in-app settings dialog)
2. Run the app and click **⟳ Sync** — it pulls your inbox and sent mail over IMAP into a local SQLite database
3. Click **⚡ Generate** to build a system prompt from your sent-mail history, capturing your tone and typical phrasing
4. Open an email and click **🤖 AI suggestions** to get 3 reply drafts in different styles; accept one, edit it, or write your own
5. Every accepted, rejected, or custom reply is logged as feedback and fed back into future suggestions

## Features

- **IMAP sync** — pulls inbox and sent folders, matches replies to their original threads, and tracks reply status per email
- **Style-matching system prompt** — analyzes up to 150 of your sent emails to infer tone, greetings, and how you handle complaints or order issues
- **3-way AI reply suggestions** — short/direct, detailed/empathetic, and formal/professional drafts per email, powered by the Anthropic API
- **Learns from feedback** — accepted suggestions, rejection reasons, and custom replies are all folded into the prompt for future suggestions
- **Auto-reply detection** — heuristically flags newsletters, notifications, and no-reply senders as not needing a response
- **Ships with no data or secrets** — configuration is empty by default; `data/config.json` and `data/emails.db` are git-ignored and never committed

## Installation

```bash
cd welltools-email-assistant
python -m venv venv

# Windows:
venv\Scripts\activate
# macOS/Linux:
source venv/bin/activate

pip install -r requirements.txt
cp .env.example .env   # then fill in your own IMAP and Anthropic credentials
python app.py
```

Then open http://localhost:5000

### IMAP settings

| Field | Description | Example |
|------|-------------|---------|
| IMAP Host | Server name | mail.example.com |
| Port | SSL port | 993 |
| Email address | Full email address | info@shop.example |
| Password | Email password | ••• |
| Inbox folder | Usually INBOX | INBOX |
| Sent folders | Comma-separated values | Sent,INBOX.Sent |

Use the **"List folders"** button in Settings to see the exact folder names available on the server.

### Anthropic API key

Register at [console.anthropic.com](https://console.anthropic.com) and create an API key. Estimated cost: ~$1-5/month for a typical ecommerce inbox.

## Project structure

```
welltools-email-assistant/
├── app.py              # Backend (Flask + IMAP + Claude API)
├── requirements.txt    # Python dependencies
├── templates/
│   └── index.html      # Frontend UI
└── data/               # Created automatically
    ├── emails.db       # SQLite database
    └── config.json     # Local configuration (do not commit)
```

## Requirements

- Python 3.9+
- flask
- flask-cors
- anthropic
- python-dotenv

## License

MIT — intended for use with your own mailbox and credentials only.
