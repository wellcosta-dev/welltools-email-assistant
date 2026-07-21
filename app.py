import os
import json
import imaplib
import email
from dotenv import load_dotenv
import email.header
import email.utils
import re
import sqlite3
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import smtplib
import anthropic
from flask import Flask, render_template, request, jsonify, redirect, url_for
from flask_cors import CORS

load_dotenv()

app = Flask(__name__)
CORS(app)

DB_PATH = "data/emails.db"
CONFIG_PATH = "data/config.json"

# ─── Database ────────────────────────────────────────────────────────────────

def init_db():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS emails (
            id TEXT PRIMARY KEY,
            subject TEXT,
            sender TEXT,
            recipient TEXT,
            date TEXT,
            body TEXT,
            html_body TEXT,
            folder TEXT,
            thread_id TEXT,
            needs_reply INTEGER DEFAULT 1,
            is_replied INTEGER DEFAULT 0,
            reply_id TEXT,
            created_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email_id TEXT,
            chosen_option INTEGER,
            chosen_text TEXT,
            rejection_reason TEXT,
            custom_reply TEXT,
            created_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS system_prompt (
            id INTEGER PRIMARY KEY,
            prompt TEXT,
            generated_at TEXT,
            email_count INTEGER
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.commit()
    conn.close()

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

# ─── Config ──────────────────────────────────────────────────────────────────

def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)

    env_map = {
        "imap_host": "IMAP_HOST",
        "imap_port": "IMAP_PORT",
        "imap_user": "IMAP_USER",
        "imap_pass": "IMAP_PASS",
        "inbox_folder": "IMAP_INBOX_FOLDER",
        "sent_folders": "IMAP_SENT_FOLDERS",
        "sync_months": "SYNC_MONTHS",
        "anthropic_api_key": "ANTHROPIC_API_KEY",
    }

    for key, env_name in env_map.items():
        value = os.environ.get(env_name)
        if value:
            cfg[key] = value

    return cfg

def save_config(cfg):
    os.makedirs("data", exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)

# ─── IMAP helpers ────────────────────────────────────────────────────────────

def decode_header_value(val):
    if val is None:
        return ""
    parts = email.header.decode_header(val)
    decoded = []
    for part, enc in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            decoded.append(str(part))
    return " ".join(decoded)

def get_body(msg):
    text_body = ""
    html_body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = str(part.get("Content-Disposition", ""))
            if "attachment" in cd:
                continue
            if ct == "text/plain" and not text_body:
                charset = part.get_content_charset() or "utf-8"
                text_body = part.get_payload(decode=True).decode(charset, errors="replace")
            elif ct == "text/html" and not html_body:
                charset = part.get_content_charset() or "utf-8"
                html_body = part.get_payload(decode=True).decode(charset, errors="replace")
    else:
        ct = msg.get_content_type()
        charset = msg.get_content_charset() or "utf-8"
        payload = msg.get_payload(decode=True)
        if payload:
            content = payload.decode(charset, errors="replace")
            if ct == "text/html":
                html_body = content
            else:
                text_body = content
    return text_body, html_body

def fetch_emails_from_folder(imap, folder_name, since_date, conn):
    try:
        status, _ = imap.select(folder_name, readonly=True)
        if status != "OK":
            return 0
    except Exception:
        return 0

    date_str = since_date.strftime("%d-%b-%Y")
    status, data = imap.search(None, f'(SINCE "{date_str}")')
    if status != "OK":
        return 0

    ids = data[0].split()
    count = 0
    c = conn.cursor()

    for uid in ids[-500:]:  # max 500 per folder
        try:
            status, msg_data = imap.fetch(uid, "(RFC822)")
            if status != "OK":
                continue
            raw = msg_data[0][1]
            msg = email.message_from_bytes(raw)

            msg_id = decode_header_value(msg.get("Message-ID", "")) or f"{folder_name}_{uid.decode()}"
            msg_id = msg_id.strip()

            existing = c.execute("SELECT id FROM emails WHERE id=?", (msg_id,)).fetchone()
            if existing:
                continue

            subject = decode_header_value(msg.get("Subject", "(no subject)"))
            sender = decode_header_value(msg.get("From", ""))
            recipient = decode_header_value(msg.get("To", ""))
            date_raw = msg.get("Date", "")
            in_reply_to = msg.get("In-Reply-To", "").strip()

            try:
                date_parsed = email.utils.parsedate_to_datetime(date_raw).isoformat()
            except Exception:
                date_parsed = datetime.now().isoformat()

            text_body, html_body = get_body(msg)

            folder_type = "sent" if any(s in folder_name.lower() for s in ["sent", "gesendet", "envoye"]) else "inbox"
            is_replied = 1 if folder_type == "sent" else 0
            needs_reply = 0 if folder_type == "sent" else 1

            c.execute("""
                INSERT OR IGNORE INTO emails
                (id, subject, sender, recipient, date, body, html_body, folder, thread_id, needs_reply, is_replied, reply_id, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (msg_id, subject, sender, recipient, date_parsed,
                  text_body[:10000], html_body[:20000],
                  folder_type, in_reply_to,
                  needs_reply, is_replied, None, datetime.now().isoformat()))
            count += 1
        except Exception as e:
            continue

    conn.commit()
    return count

def sync_emails():
    cfg = load_config()
    required = ["imap_host", "imap_user", "imap_pass"]
    if not all(cfg.get(k) for k in required):
        return {"error": "IMAP settings are missing"}

    months = int(cfg.get("sync_months", 3))
    since = datetime.now() - timedelta(days=30 * months)

    try:
        imap = imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg.get("imap_port", 993)))
        imap.login(cfg["imap_user"], cfg["imap_pass"])
    except Exception as e:
        return {"error": f"IMAP connection error: {e}"}

    conn = get_db()
    total = 0

    # Inbox
    inbox_folder = cfg.get("inbox_folder", "INBOX")
    total += fetch_emails_from_folder(imap, inbox_folder, since, conn)

    # Sent folders - try common names
    sent_folders = cfg.get("sent_folders", "").split(",") if cfg.get("sent_folders") else []
    if not sent_folders:
        sent_folders = ["Sent", "Sent Messages", "Sent Items", "INBOX.Sent", "[Gmail]/Sent Mail"]

    for folder in sent_folders:
        folder = folder.strip()
        if folder:
            total += fetch_emails_from_folder(imap, folder, since, conn)

    imap.logout()
    conn.close()

    # Link replies
    link_threads()
    return {"synced": total}

def link_threads():
    """Mark inbox emails as replied if we have a sent email referencing them."""
    conn = get_db()
    c = conn.cursor()
    sent = c.execute("SELECT id, thread_id FROM emails WHERE folder='sent' AND thread_id != ''").fetchall()
    for row in sent:
        if row["thread_id"]:
            c.execute("UPDATE emails SET is_replied=1, needs_reply=0, reply_id=? WHERE id=?",
                      (row["id"], row["thread_id"]))
    conn.commit()
    conn.close()

# ─── AI helpers ──────────────────────────────────────────────────────────────

def get_anthropic_client():
    cfg = load_config()
    api_key = cfg.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise ValueError("Anthropic API key is missing")
    return anthropic.Anthropic(api_key=api_key)

def get_system_prompt():
    conn = get_db()
    row = conn.execute("SELECT prompt FROM system_prompt ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    if row:
        return row["prompt"]
    return None

def generate_system_prompt():
    conn = get_db()
    sent_emails = conn.execute("""
        SELECT e.subject, e.body, e.recipient,
               i.subject as orig_subject, i.body as orig_body, i.sender as orig_sender
        FROM emails e
        LEFT JOIN emails i ON e.thread_id = i.id
        WHERE e.folder = 'sent'
        ORDER BY e.date DESC
        LIMIT 150
    """).fetchall()
    conn.close()

    if len(sent_emails) < 5:
        return {"error": "Not enough sent emails to analyze (minimum 5 required)"}

    examples = []
    for row in sent_emails[:80]:
        entry = f"Subject: {row['subject']}\n"
        if row['orig_body']:
            entry += f"Original question: {row['orig_body'][:300]}\n"
        entry += f"Reply: {row['body'][:500]}\n"
        examples.append(entry)

    examples_text = "\n---\n".join(examples)

    client = get_anthropic_client()
    response = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=2000,
        messages=[{
            "role": "user",
            "content": f"""The following sent emails are from an ecommerce shop's customer service.
Analyze the style, tone, and typical phrasing of the replies, and produce a detailed system prompt
that an AI assistant would be given so it can reply in a similar style.

The system prompt should include:
1. A description of the communication style (formal/informal)
2. Typical greeting and closing phrases
3. How complaints, questions, and order issues are handled
4. What tone should be avoided
5. Any specific product/process knowledge that can be inferred from the replies

EMAILS:
{examples_text}

Return only the system prompt, nothing else."""
        }]
    )

    prompt_text = response.content[0].text

    conn = get_db()
    conn.execute("INSERT INTO system_prompt (prompt, generated_at, email_count) VALUES (?,?,?)",
                 (prompt_text, datetime.now().isoformat(), len(sent_emails)))
    conn.commit()
    conn.close()

    return {"prompt": prompt_text, "email_count": len(sent_emails)}

def classify_needs_reply(subject, body, sender):
    """Quick heuristic + AI check whether email needs a reply."""
    # Auto-reply / notification heuristics
    no_reply_patterns = [
        r"no.?reply", r"noreply", r"donotreply", r"mailer.daemon",
        r"unsubscribe", r"notification",
        r"automated", r"newsletter", r"invoice"
    ]
    combined = f"{subject} {sender} {body[:200]}".lower()
    for pattern in no_reply_patterns:
        if re.search(pattern, combined):
            return False, "Automated message / notification"
    return True, ""

def generate_reply_suggestions(email_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    if not row:
        conn.close()
        return {"error": "Email not found"}

    # Get original email if this is a thread
    original = None
    if row["thread_id"]:
        original = conn.execute("SELECT * FROM emails WHERE id=?", (row["thread_id"],)).fetchone()

    # Get feedback history for learning
    feedback_rows = conn.execute("""
        SELECT f.chosen_text, f.rejection_reason, f.custom_reply,
               e.subject, e.body
        FROM feedback f
        JOIN emails e ON f.email_id = e.id
        ORDER BY f.created_at DESC LIMIT 20
    """).fetchall()
    conn.close()

    system_prompt = get_system_prompt() or ""

    feedback_context = ""
    if feedback_rows:
        feedback_context = "\n\nPRIOR FEEDBACK (learning):\n"
        for fb in feedback_rows[:10]:
            if fb["chosen_text"]:
                feedback_context += f"✓ Style of accepted reply: {fb['chosen_text'][:200]}\n"
            if fb["rejection_reason"]:
                feedback_context += f"✗ Rejected because: {fb['rejection_reason']}\n"
            if fb["custom_reply"]:
                feedback_context += f"✓ Custom reply: {fb['custom_reply'][:200]}\n"

    email_context = f"""Subject: {row['subject']}
From: {row['sender']}
Date: {row['date']}
Message:
{row['body'][:2000]}"""

    if original:
        email_context = f"""ORIGINAL EMAIL (being replied to):
Subject: {original['subject']}
{original['body'][:500]}

CURRENT EMAIL:
{email_context}"""

    client = get_anthropic_client()
    response = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=2500,
        system=system_prompt + feedback_context,
        messages=[{
            "role": "user",
            "content": f"""Draft 3 different reply options for the email below.
The 3 options should differ in style/length/approach, but all must be appropriate.

Respond in EXACTLY this JSON format, with no other text:
{{
  "needs_reply": true,
  "reason": "",
  "suggestions": [
    {{"id": 1, "label": "Short and direct", "text": "..."}},
    {{"id": 2, "label": "Detailed and empathetic", "text": "..."}},
    {{"id": 3, "label": "Formal and professional", "text": "..."}}
  ]
}}

If no reply is needed (automated message, spam, etc.):
{{"needs_reply": false, "reason": "Why no reply is needed", "suggestions": []}}

EMAIL:
{email_context}"""
        }]
    )

    try:
        result = json.loads(response.content[0].text)
    except json.JSONDecodeError:
        # Try to extract JSON
        text = response.content[0].text
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if match:
            result = json.loads(match.group())
        else:
            result = {"needs_reply": True, "suggestions": [
                {"id": 1, "label": "Default", "text": response.content[0].text}
            ]}

    # Update needs_reply in DB
    if not result.get("needs_reply", True):
        conn = get_db()
        conn.execute("UPDATE emails SET needs_reply=0 WHERE id=?", (email_id,))
        conn.commit()
        conn.close()

    return result

# ─── Routes ──────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/config", methods=["GET"])
def get_config():
    cfg = load_config()
    safe = {k: v for k, v in cfg.items() if "pass" not in k.lower()}
    safe["imap_pass"] = "***" if cfg.get("imap_pass") else ""
    safe["smtp_pass"] = "***" if cfg.get("smtp_pass") else ""
    return jsonify(safe)

@app.route("/api/config", methods=["POST"])
def set_config():
    data = request.json
    cfg = load_config()
    for k, v in data.items():
        if v == "***":
            continue  # Don't overwrite masked passwords
        cfg[k] = v
    save_config(cfg)
    return jsonify({"ok": True})

@app.route("/api/sync", methods=["POST"])
def sync():
    result = sync_emails()
    return jsonify(result)

@app.route("/api/emails")
def list_emails():
    folder = request.args.get("folder", "inbox")
    status = request.args.get("status", "all")  # all, pending, replied, no_reply
    search = request.args.get("search", "")
    page = int(request.args.get("page", 1))
    per_page = 30

    conn = get_db()
    query = "SELECT * FROM emails WHERE folder=?"
    params = [folder]

    if status == "pending":
        query += " AND needs_reply=1 AND is_replied=0"
    elif status == "replied":
        query += " AND is_replied=1"
    elif status == "no_reply":
        query += " AND needs_reply=0"

    if search:
        query += " AND (subject LIKE ? OR sender LIKE ? OR body LIKE ?)"
        s = f"%{search}%"
        params += [s, s, s]

    total = conn.execute(query.replace("SELECT *", "SELECT COUNT(*)"), params).fetchone()[0]
    query += " ORDER BY date DESC LIMIT ? OFFSET ?"
    params += [per_page, (page - 1) * per_page]

    rows = conn.execute(query, params).fetchall()
    conn.close()

    emails = []
    for r in rows:
        emails.append({
            "id": r["id"],
            "subject": r["subject"],
            "sender": r["sender"],
            "recipient": r["recipient"],
            "date": r["date"],
            "body_preview": (r["body"] or "")[:200],
            "folder": r["folder"],
            "needs_reply": bool(r["needs_reply"]),
            "is_replied": bool(r["is_replied"]),
        })

    return jsonify({"emails": emails, "total": total, "page": page, "per_page": per_page})

@app.route("/api/emails/<path:email_id>")
def get_email(email_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "Not found"}), 404
    return jsonify(dict(row))

@app.route("/api/emails/<path:email_id>/suggestions", methods=["GET"])
def get_suggestions(email_id):
    result = generate_reply_suggestions(email_id)
    return jsonify(result)

@app.route("/api/feedback", methods=["POST"])
def save_feedback():
    data = request.json
    email_id = data.get("email_id")
    chosen_option = data.get("chosen_option")  # 1,2,3 or 0=none
    chosen_text = data.get("chosen_text", "")
    rejection_reason = data.get("rejection_reason", "")
    custom_reply = data.get("custom_reply", "")

    conn = get_db()
    conn.execute("""
        INSERT INTO feedback (email_id, chosen_option, chosen_text, rejection_reason, custom_reply, created_at)
        VALUES (?,?,?,?,?,?)
    """, (email_id, chosen_option, chosen_text, rejection_reason, custom_reply, datetime.now().isoformat()))

    if chosen_option and chosen_option > 0:
        conn.execute("UPDATE emails SET is_replied=1, needs_reply=0 WHERE id=?", (email_id,))

    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/emails/<path:email_id>/mark", methods=["POST"])
def mark_email(email_id):
    data = request.json
    conn = get_db()
    if "needs_reply" in data:
        conn.execute("UPDATE emails SET needs_reply=? WHERE id=?", (int(data["needs_reply"]), email_id))
    if "is_replied" in data:
        conn.execute("UPDATE emails SET is_replied=? WHERE id=?", (int(data["is_replied"]), email_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/system-prompt", methods=["GET"])
def api_get_system_prompt():
    prompt = get_system_prompt()
    conn = get_db()
    row = conn.execute("SELECT generated_at, email_count FROM system_prompt ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return jsonify({
        "prompt": prompt,
        "generated_at": row["generated_at"] if row else None,
        "email_count": row["email_count"] if row else 0
    })

@app.route("/api/system-prompt/generate", methods=["POST"])
def api_generate_system_prompt():
    result = generate_system_prompt()
    return jsonify(result)

@app.route("/api/system-prompt", methods=["POST"])
def api_save_system_prompt():
    data = request.json
    conn = get_db()
    conn.execute("INSERT INTO system_prompt (prompt, generated_at, email_count) VALUES (?,?,?)",
                 (data["prompt"], datetime.now().isoformat(), 0))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/stats")
def stats():
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM emails WHERE folder='inbox'").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM emails WHERE folder='inbox' AND needs_reply=1 AND is_replied=0").fetchone()[0]
    replied = conn.execute("SELECT COUNT(*) FROM emails WHERE folder='inbox' AND is_replied=1").fetchone()[0]
    no_reply = conn.execute("SELECT COUNT(*) FROM emails WHERE folder='inbox' AND needs_reply=0").fetchone()[0]
    feedback_count = conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
    conn.close()
    return jsonify({
        "total": total,
        "pending": pending,
        "replied": replied,
        "no_reply": no_reply,
        "feedback_count": feedback_count
    })

@app.route("/api/imap/folders", methods=["POST"])
def list_imap_folders():
    data = request.json
    try:
        imap = imaplib.IMAP4_SSL(data["host"], int(data.get("port", 993)))
        imap.login(data["user"], data["pass"])
        status, folders = imap.list()
        imap.logout()
        result = []
        for f in folders:
            decoded = f.decode() if isinstance(f, bytes) else f
            parts = decoded.split('"')
            name = parts[-1].strip().strip('"') if parts else decoded
            result.append(name)
        return jsonify({"folders": result})
    except Exception as e:
        return jsonify({"error": str(e)})

if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000)
