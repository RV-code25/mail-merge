import base64
import csv
import hmac
import html as htmllib
import io
import json
import os
import hashlib
import re
import secrets
import smtplib
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from email.message import EmailMessage
from functools import wraps
from urllib.parse import quote
import urllib.error
import urllib.request

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for

load_dotenv()

app = Flask(__name__)
_secret = os.environ.get("SECRET_KEY", "").strip()
if not _secret:
    print("WARNING: SECRET_KEY set pannala. Random key use aagum (restart-la login reset aagum).")
    _secret = secrets.token_hex(32)
app.secret_key = _secret
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("BASE_URL", "").startswith("https://")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB CSV limit

APP_USERNAME = os.environ.get("APP_USERNAME", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
SMTP_SERVER = os.environ.get("SMTP_SERVER", "smtp.hostinger.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
DAILY_CAP = int(os.environ.get("DAILY_CAP", "1000"))
DB_PATH = os.environ.get("DB_PATH", "mailer.db")

# "smtp" = Hostinger SMTP (465). "api" = Hostinger Mail API over HTTPS (works on Render free).
SEND_METHOD = os.environ.get("SEND_METHOD", "smtp").strip().lower()
MAIL_API_TOKEN = os.environ.get("MAIL_API_TOKEN", "").strip()
MAIL_API_BASE = "https://api.mail.hostinger.com"
_resource_ids = {}  # mailbox address -> mailboxResourceId (filled from GET /api/v1/me)
# Public URL of the deployed app (e.g. https://mailer.onrender.com). Tracking needs this.
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
TRACKING_ON = bool(BASE_URL)

PIXEL = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
URL_RE = re.compile(r"https?://[^\s<>\"'*~]+")

jobs = {}  # job_id -> status (memory only)


# ---------- Database ----------
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db():
    conn = get_db()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sent (
            email   TEXT PRIMARY KEY,
            sender  TEXT NOT NULL,
            job_id  TEXT,
            sent_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS tracking (
            token   TEXT PRIMARY KEY,
            email   TEXT NOT NULL,
            sender  TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            opens   INTEGER NOT NULL DEFAULT 0,
            clicks  INTEGER NOT NULL DEFAULT 0
        )"""
    )
    conn.commit()
    conn.close()


def already_sent_emails():
    conn = get_db()
    rows = conn.execute("SELECT email FROM sent").fetchall()
    conn.close()
    return {r["email"] for r in rows}


def already_sent(email):
    conn = get_db()
    row = conn.execute("SELECT 1 FROM sent WHERE email = ?", (email.lower(),)).fetchone()
    conn.close()
    return row is not None


def sent_today(sender):
    today = datetime.now().strftime("%Y-%m-%d")
    conn = get_db()
    n = conn.execute(
        "SELECT COUNT(*) FROM send_log WHERE sender = ? AND sent_at LIKE ?",
        (sender, today + "%"),
    ).fetchone()[0]
    conn.close()
    return n


def record_sent(email, sender, job_id):
    conn = get_db()
    conn.execute(
        "INSERT OR IGNORE INTO sent (email, sender, job_id, sent_at) VALUES (?, ?, ?, ?)",
        (email.lower(), sender, job_id, now_str()),
    )
    conn.commit()
    conn.close()


def add_tracking(token, email, sender):
    conn = get_db()
    conn.execute(
        "INSERT INTO tracking (token, email, sender, sent_at) VALUES (?, ?, ?, ?)",
        (token, email, sender, now_str()),
    )
    conn.commit()
    conn.close()


def bump(token, column):
    """Open/click count +1. Returns False if the token is unknown."""
    if column not in ("opens", "clicks"):
        return False
    conn = get_db()
    cur = conn.execute(f"UPDATE tracking SET {column} = {column} + 1 WHERE token = ?", (token,))
    conn.commit()
    found = cur.rowcount > 0
    conn.close()
    return found


def tracking_stats():
    conn = get_db()
    row = conn.execute(
        """SELECT COUNT(*) AS sent,
                  SUM(CASE WHEN opens > 0 THEN 1 ELSE 0 END) AS unique_opens,
                  SUM(CASE WHEN clicks > 0 THEN 1 ELSE 0 END) AS unique_clicks,
                  COALESCE(SUM(opens), 0) AS total_opens,
                  COALESCE(SUM(clicks), 0) AS total_clicks
           FROM tracking"""
    ).fetchone()
    conn.close()
    stats = {k: (row[k] or 0) for k in row.keys()}
    sent = stats["sent"]
    stats["open_pct"] = round(stats["unique_opens"] / sent * 100) if sent else 0
    stats["click_pct"] = round(stats["unique_clicks"] / sent * 100) if sent else 0
    return stats


def init_templates():
    conn = get_db()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS templates (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT UNIQUE NOT NULL,
            subject    TEXT NOT NULL,
            body       TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    conn.commit()
    conn.close()


def init_send_log():
    conn = get_db()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS send_log (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            email   TEXT NOT NULL,
            sender  TEXT NOT NULL,
            job_id  TEXT,
            mode    TEXT,
            sent_at TEXT NOT NULL
        )"""
    )
    # one-time copy of old history so today's daily count is not reset after upgrade
    if conn.execute("SELECT COUNT(*) FROM send_log").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO send_log (email, sender, job_id, mode, sent_at) "
            "SELECT email, sender, job_id, 'old', sent_at FROM sent"
        )
    conn.commit()
    conn.close()


def record_send_log(email, sender, job_id, mode):
    conn = get_db()
    conn.execute(
        "INSERT INTO send_log (email, sender, job_id, mode, sent_at) VALUES (?, ?, ?, ?, ?)",
        (email.lower(), sender, job_id, mode, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()


init_db()
init_templates()
init_send_log()


# ---------- Mailboxes (from environment variables) ----------
def get_mailboxes():
    boxes = []
    for n in (1, 2):
        user = os.environ.get(f"MAILBOX{n}_USER", "").strip()
        pwd = os.environ.get(f"MAILBOX{n}_PASS", "")
        if user and pwd:
            boxes.append({"id": str(n), "user": user, "pass": pwd})
    return boxes


PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def norm_key(k):
    return re.sub(r"[\s_\-]+", "_", (k or "").strip().lower())


def fill(template, row):
    """{Article Title} / {article_title} / {ORCID} - any case, spaces or underscores all match CSV headers."""
    lookup = {norm_key(k): (v or "").strip() for k, v in row.items() if k}

    def repl(m):
        return lookup.get(norm_key(m.group(1)), m.group(0))

    return PLACEHOLDER_RE.sub(repl, template)


def fmt(s):
    """Escape text, then **bold** -> <b>, ~~strike~~ -> <s>."""
    s = htmllib.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s, flags=re.S)
    s = re.sub(r"~~(.+?)~~", r"<s>\1</s>", s, flags=re.S)
    return s


def to_plain(text):
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S)
    return re.sub(r"~~(.+?)~~", r"\1", s, flags=re.S)


def click_link(token, url):
    sig = hmac.new(app.secret_key.encode(), f"{token}|{url}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{BASE_URL}/c/{token}?u={quote(url, safe='')}&s={sig}"


def build_message(sender, to, subject, text, token):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject

    plain = to_plain(text)

    # Plain-text version (links go through click tracker when tracking is on)
    if TRACKING_ON:
        plain_out = URL_RE.sub(
            lambda m: click_link(token, m.group(0)), plain
        )
    else:
        plain_out = plain
    msg.set_content(plain_out)

    # HTML version: bold/strike + links (+ invisible open-tracking pixel when on)
    parts, pos = [], 0
    for m in URL_RE.finditer(text):
        parts.append(fmt(text[pos:m.start()]))
        url = m.group(0)
        href = click_link(token, url) if TRACKING_ON else url
        parts.append(f'<a href="{htmllib.escape(href, quote=True)}">{htmllib.escape(url)}</a>')
        pos = m.end()
    parts.append(fmt(text[pos:]))
    body_html = "".join(parts).replace("\n", "<br>")

    pixel = ""
    if TRACKING_ON:
        pixel = f'<img src="{BASE_URL}/o/{token}" width="1" height="1" alt="" style="display:none">'

    msg.add_alternative(
        '<html><body style="font-family:Arial,sans-serif;font-size:14px">'
        + body_html + pixel + "</body></html>",
        subtype="html",
    )
    return msg


def mail_api(method, path, body=None):
    """Call the Hostinger Mail API. Waits and retries when rate limited (429)."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    for attempt in range(4):
        req = urllib.request.Request(
            MAIL_API_BASE + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {MAIL_API_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(int(e.headers.get("Retry-After") or 10))
                continue
            detail = e.read().decode("utf-8", "ignore")[:300]
            raise RuntimeError(f"Mail API {e.code}: {detail}")
    raise RuntimeError("Mail API: rate limit repeat aagudhu, konjam neram kazhichu try pannunga")


def collect_resource_ids(obj, out):
    """Walk the /me response and pick every {address, resourceId} pair, whatever the nesting."""
    if isinstance(obj, dict):
        if "resourceId" in obj and "address" in obj:
            out[str(obj["address"]).lower()] = obj["resourceId"]
        for v in obj.values():
            collect_resource_ids(v, out)
    elif isinstance(obj, list):
        for v in obj:
            collect_resource_ids(v, out)
    return out


def resource_id_for(address):
    if address.lower() not in _resource_ids:
        collect_resource_ids(mail_api("GET", "/api/v1/me"), _resource_ids)
    if address.lower() not in _resource_ids:
        raise RuntimeError(f"{address} mailbox token-la illa. Hostinger Agentic Mail token scope check pannunga.")
    return _resource_ids[address.lower()]


def send_via_api(sender, msg):
    body = {
        "to": [msg["To"]],  # Mail API wants a list of addresses
        "subject": msg["Subject"],
        "text": msg.get_body(preferencelist=("plain",)).get_content(),
    }
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is not None:
        body["html"] = html_part.get_content()
    mail_api("POST", f"/api/v1/mailboxes/{resource_id_for(sender)}/send", body)


def run_job(job_id, boxes, rows, templates, delay, mode):
    job = jobs[job_id]
    # ORCID / No ORCID: already sent emails skip. Custom: always send (re-send allowed).
    seen_in_job = set()  # same email twice in one CSV -> sent only once
    idx = 0

    try:
        for row in rows:
            if job["stop"]:
                job["log"].append("Stopped by user.")
                break

            email = (row.get("email") or "").strip()
            if not email or "@" not in email or email.lower() in seen_in_job:
                job["skipped"] += 1
                continue
            seen_in_job.add(email.lower())
            if mode != "custom" and already_sent(email):
                job["skipped"] += 1
                continue

            # ORCID irundha left template, illana right template
            group = "orcid" if (row.get("orcid") or "").strip() else "no_orcid"
            subject_tpl, body_tpl = templates[group]
            if not subject_tpl or not body_tpl:
                job["skipped"] += 1
                continue

            chosen = None
            for step in range(len(boxes)):
                i = (idx + step) % len(boxes)
                if sent_today(boxes[i]["user"]) < DAILY_CAP:
                    chosen = i
                    break
            if chosen is None:
                job["log"].append("All mailboxes reached today's limit. Stopped.")
                break
            idx = (chosen + 1) % len(boxes)
            acc = boxes[chosen]

            token = uuid.uuid4().hex
            msg = build_message(
                acc["user"], email,
                fill(subject_tpl, row), fill(body_tpl, row), token,
            )

            try:
                if SEND_METHOD == "api":
                    send_via_api(acc["user"], msg)
                else:
                    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=30) as s:
                        s.login(acc["user"], acc["pass"])
                        s.send_message(msg)
                record_sent(email, acc["user"], job_id)
                record_send_log(email, acc["user"], job_id, mode)
                if TRACKING_ON:
                    add_tracking(token, email, acc["user"])
                job["sent"] += 1
                job["log"].append(f"OK    {email}  [{group}]  (from {acc['user']})")
            except Exception as e:
                job["failed"] += 1
                job["log"].append(f"FAIL  {email}  [{group}]: {e}")

            job["done"] += 1

            end = time.time() + delay
            while time.time() < end and not job["stop"]:
                time.sleep(0.5)
    finally:
        job["finished"] = True
        job["log"].append("Finished.")


# ---------- Login ----------
def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("auth"):
            if request.path == "/":
                return redirect(url_for("login"))
            return jsonify(error="Session expired. Page refresh pannunga."), 401
        return f(*args, **kwargs)
    return wrapper


_login_failures = []


def too_many_failures():
    cutoff = time.time() - 900  # 15 minutes
    _login_failures[:] = [t for t in _login_failures if t > cutoff]
    return len(_login_failures) >= 5


# 5) security headers + block cross-site POSTs
@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; frame-ancestors 'none'; form-action 'self'"
    )
    return resp


@app.before_request
def block_cross_site_posts():
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
            return jsonify(error="Cross-site request blocked."), 403


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        u = request.form.get("username", "")
        p = request.form.get("password", "")
        ok_user = hmac.compare_digest(u.encode(), APP_USERNAME.encode())
        ok_pass = bool(APP_PASSWORD) and hmac.compare_digest(p.encode(), APP_PASSWORD.encode())
        if too_many_failures():
            error = "Romba thadava wrong password. 15 minute kazhichu try pannunga."
        elif ok_user and ok_pass:
            session["auth"] = True
            _login_failures.clear()
            return redirect(url_for("index"))
        else:
            _login_failures.append(time.time())
            error = "Username or password thappu."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- Public tracking endpoints (recipients hit these, no login) ----------
@app.route("/o/<token>")
def track_open(token):
    bump(token, "opens")
    return Response(PIXEL, mimetype="image/gif", headers={"Cache-Control": "no-store"})


@app.route("/c/<token>")
def track_click(token):
    target = request.args.get("u", "")
    sig = request.args.get("s", "")
    expected = hmac.new(app.secret_key.encode(), f"{token}|{target}".encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        return "Invalid link", 400
    if not target.startswith(("http://", "https://")):
        return "Invalid link", 400
    if not bump(token, "clicks"):
        return "Link expired", 404
    return redirect(target, code=302)


# ---------- App pages & API ----------
@app.route("/")
@login_required
def index():
    boxes = [
        {"id": b["id"], "user": b["user"], "sent_today": sent_today(b["user"])}
        for b in get_mailboxes()
    ]
    return render_template(
        "index.html",
        cap=DAILY_CAP,
        boxes=boxes,
        tracking_on=TRACKING_ON,
        stats=tracking_stats(),
    )


@app.route("/templates", methods=["GET"])
@login_required
def list_templates():
    conn = get_db()
    rows = conn.execute("SELECT id, name FROM templates ORDER BY name").fetchall()
    conn.close()
    return jsonify([{"id": r["id"], "name": r["name"]} for r in rows])


@app.route("/templates/<int:tid>", methods=["GET"])
@login_required
def get_template(tid):
    conn = get_db()
    r = conn.execute("SELECT id, name, subject, body FROM templates WHERE id = ?", (tid,)).fetchone()
    conn.close()
    if not r:
        return jsonify(error="Template kidaikkala"), 404
    return jsonify({"id": r["id"], "name": r["name"], "subject": r["subject"], "body": r["body"]})


@app.route("/templates", methods=["POST"])
@login_required
def save_template():
    name = request.form.get("name", "").strip()
    subject = request.form.get("subject_c", "").strip()
    body = request.form.get("body_c", "").strip()
    if not name or not subject or not body:
        return jsonify(error="Template name, subject, body ellaam venum."), 400
    conn = get_db()
    conn.execute(
        """INSERT INTO templates (name, subject, body, updated_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(name) DO UPDATE SET
             subject = excluded.subject, body = excluded.body, updated_at = excluded.updated_at""",
        (name, subject, body, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM templates WHERE name = ?", (name,)).fetchone()
    conn.close()
    return jsonify(id=row["id"], name=name)


@app.route("/templates/<int:tid>", methods=["DELETE"])
@login_required
def delete_template(tid):
    conn = get_db()
    conn.execute("DELETE FROM templates WHERE id = ?", (tid,))
    conn.commit()
    conn.close()
    return jsonify(ok=True)


@app.route("/start", methods=["POST"])
@login_required
def start():
    selected = request.form.getlist("mailbox")
    boxes = [b for b in get_mailboxes() if b["id"] in selected]
    if not boxes:
        return jsonify(error="Kammiyaana oru mailbox select pannunga."), 400

    subject_a = request.form.get("subject_a", "").strip()
    body_a = request.form.get("body_a", "").strip()
    subject_b = request.form.get("subject_b", "").strip()
    body_b = request.form.get("body_b", "").strip()
    mode = request.form.get("mode", "split")
    subject_c = request.form.get("subject_c", "").strip()
    body_c = request.form.get("body_c", "").strip()
    if mode == "custom":
        if not (subject_c and body_c):
            return jsonify(error="Custom template-la subject, body ellaam fill pannunga."), 400
    elif not (subject_a and body_a) and not (subject_b and body_b):
        return jsonify(error="Left or right, kaminaa oru message full-a fill pannunga."), 400

    file = request.files.get("csv")
    if not file:
        return jsonify(error="CSV file upload pannunga."), 400

    try:
        text = file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify(error="CSV file UTF-8 format-la save pannunga."), 400

    reader = csv.DictReader(io.StringIO(text))
    fields = reader.fieldnames or []
    if "email" not in fields or (mode != "custom" and "orcid" not in fields):
        return jsonify(error="CSV-la 'email' and 'orcid' columns irukkanum (orcid empty-a irukkalaam)."), 400
    rows = list(reader)

    if mode == "custom":
        # Same message for every row (ORCID irundhaalum illaiyaalum)
        templates = {"orcid": (subject_c, body_c), "no_orcid": (subject_c, body_c)}
    else:
        templates = {
            "orcid": (subject_a, body_a),
            "no_orcid": (subject_b, body_b),
        }

    try:
        delay = float(request.form.get("delay", 45))
    except ValueError:
        delay = 45
    delay = max(1, min(delay, 600))

    if any(not j["finished"] for j in jobs.values()):
        return jsonify(error="Oru send already running. Mudinja vara wait pannunga, illa Stop pannunga."), 409

    job_id = uuid.uuid4().hex
    jobs[job_id] = {
        "total": len(rows), "done": 0, "sent": 0, "failed": 0,
        "skipped": 0, "log": [], "stop": False, "finished": False,
    }
    threading.Thread(
        target=run_job,
        args=(job_id, boxes, rows, templates, delay, mode),
        daemon=True,
    ).start()
    return jsonify(job_id=job_id)


@app.route("/status/<job_id>")
@login_required
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="Job kidaikkala"), 404
    return jsonify({**job, "log": job["log"][-60:]})


@app.route("/stop/<job_id>", methods=["POST"])
@login_required
def stop(job_id):
    if job_id in jobs:
        jobs[job_id]["stop"] = True
    return jsonify(ok=True)


@app.route("/import-sent", methods=["POST"])
@login_required
def import_sent():
    """Already sent list import: local mailer.db-la irundha emails-ah online-la duplicate-skip-kku add pannum."""
    f = request.files.get("sent_csv")
    if not f:
        return jsonify(error="CSV file upload pannunga."), 400
    try:
        text = f.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify(error="CSV UTF-8 format-la irukkanum."), 400

    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return jsonify(error="CSV empty-a irukku."), 400
    header = [h.strip().lower() for h in rows[0]]
    if "email" not in header:
        return jsonify(error="CSV-la 'email' column irukkanum."), 400
    idx = header.index("email")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    conn = get_db()
    for r in rows[1:]:
        if len(r) <= idx:
            continue
        email = r[idx].strip().lower()
        if "@" not in email:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO sent (email, sender, job_id, sent_at) VALUES (?, ?, ?, ?)",
            (email, "imported", "import", now),
        )
        added += cur.rowcount
    conn.commit()
    conn.close()
    return jsonify(added=added, rows_in_file=len(rows) - 1)


@app.route("/export-sent")
@login_required
def export_sent():
    """Ella sent emails-ah CSV-a download pannum. Adhai next time import panna duplicate varaadhu."""
    conn = get_db()
    rows = conn.execute("SELECT email, sender, sent_at FROM sent ORDER BY sent_at").fetchall()
    conn.close()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["email", "sender", "sent_at"])
    for r in rows:
        w.writerow([r["email"], r["sender"], r["sent_at"]])
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sent_emails.csv"},
    )


@app.route("/api-check")
@login_required
def api_check():
    """Open after login to confirm the Mail API token and mailbox IDs before a big send."""
    try:
        ids = collect_resource_ids(mail_api("GET", "/api/v1/me"), {})
        return jsonify(ok=True, send_method=SEND_METHOD, mailboxes=ids)
    except Exception as e:
        return jsonify(ok=False, send_method=SEND_METHOD, error=str(e)), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
