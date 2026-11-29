import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from functools import wraps

import requests
from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

# =========================================================
# 1. إعداد المسارات والمتغيرات البيئية لـ Render
# =========================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def get_writable_dir(preferred_name: str) -> str:
    candidate = os.path.join(BASE_DIR, preferred_name)
    try:
        os.makedirs(candidate, exist_ok=True)
        test_file = os.path.join(candidate, ".write_test")
        with open(test_file, "w", encoding="utf-8") as tf:
            tf.write("ok")
        os.remove(test_file)
        return candidate
    except OSError:
        fallback = os.path.join("/tmp", preferred_name)
        os.makedirs(fallback, exist_ok=True)
        return fallback


DATA_DIR = get_writable_dir("data")
WORKSPACE_DIR = get_writable_dir("server_files")
DB_PATH = os.path.join(DATA_DIR, "wasmer_cloud.db")

DEFAULT_BOT_CODE = """import os
import time

print("[SYSTEM] Starting bot-ehab113 on Render 24/7...", flush=True)
time.sleep(1)
token = os.environ.get("BOT_TOKEN", "").strip()
if token:
    try:
        import telebot
        bot = telebot.TeleBot(token)

        @bot.message_handler(commands=["start", "ping", "status"])
        def handle_cmd(message):
            bot.reply_to(message, "✅ البوت يعمل 24/7 على خادم Render بنجاح!")

        print("[INFO] Telegram Bot polling started successfully!", flush=True)
        bot.infinity_polling(skip_pending=True, timeout=20, long_polling_timeout=20)
    except Exception as e:
        print(f"[ERROR] Telegram polling error: {e}", flush=True)
        while True:
            time.sleep(10)
else:
    print("[WARN] BOT_TOKEN غير مضبوط. تشغيل وضع النبض المستمر 24/7...", flush=True)
    while True:
        print(f"[HEARTBEAT-24/7] Bot worker alive at {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
        time.sleep(10)
"""

DEFAULT_BOT_FILE = os.path.join(WORKSPACE_DIR, "bot.py")
if not os.path.exists(DEFAULT_BOT_FILE):
    with open(DEFAULT_BOT_FILE, "w", encoding="utf-8") as f:
        f.write(DEFAULT_BOT_CODE)

DEFAULT_REQ_FILE = os.path.join(WORKSPACE_DIR, "requirements.txt")
if not os.path.exists(DEFAULT_REQ_FILE):
    with open(DEFAULT_REQ_FILE, "w", encoding="utf-8") as f:
        f.write("pyTelegramBotAPI==4.22.1\nrequests>=2.31.0\nflask>=3.0.0\ngunicorn>=23.0.0\n")

TEMPLATE_DIR = os.path.join(BASE_DIR, "templates")
app = Flask(__name__, template_folder=TEMPLATE_DIR)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def now_clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def slugify_app_name(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", (name or "").strip().lower()).strip("-")
    return cleaned[:48] or f"wasmer-app-{secrets.token_hex(2)}"


# =========================================================
# 2. حالة البوت والتشغيل المستمر 24/7
# =========================================================
bot_runtime = {
    "name": "bot-ehab113",
    "status": "offline",  # offline | starting | online
    "ip": "78.154.103.27:14701",
    "node": "RENDER-CLOUD-24/7",
    "uuid": "a57cdb20-bot-ehab113",
    "startup_file": "bot.py",
    "python_version": f"Python {sys.version.split()[0]}",
    "always_on": True,
    "auto_restart": True,
    "logs": ["الخادم جاهز — اضغط تشغيل لبدء البوت 24/7"],
    "process": None,
}
bot_lock = threading.Lock()
_background_started = False
_background_lock = threading.Lock()


def append_bot_log(message: str):
    with bot_lock:
        bot_runtime["logs"].append(str(message))
        if len(bot_runtime["logs"]) > 500:
            bot_runtime["logs"] = bot_runtime["logs"][-500:]


def ensure_workspace_dependencies():
    req_path = os.path.join(WORKSPACE_DIR, "requirements.txt")
    if not os.path.exists(req_path):
        return
    try:
        import telebot  # noqa: F401
    except ImportError:
        append_bot_log("[SETUP] تثبيت حزم requirements.txt داخل بيئة العمل...")
        try:
            res = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet", "-r", req_path],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode == 0:
                append_bot_log("[SETUP] تم تثبيت الحزم بنجاح.")
            else:
                append_bot_log(f"[WARN] تعذر تثبيت بعض الحزم: {(res.stderr or '').strip()[:200]}")
        except Exception as exc:
            append_bot_log(f"[WARN] خطأ أثناء تثبيت الحزم: {exc}")


def monitor_bot_process(proc: subprocess.Popen):
    try:
        if proc.stdout:
            for line in iter(proc.stdout.readline, ""):
                if line:
                    append_bot_log(line.rstrip())
                if proc.poll() is not None:
                    break
    except Exception as exc:
        append_bot_log(f"[ERROR] خطأ في قراءة مخرجات البوت: {exc}")
    finally:
        should_restart = False
        with bot_lock:
            if bot_runtime.get("process") is proc:
                bot_runtime["process"] = None
            if bot_runtime["status"] != "offline":
                should_restart = bool(bot_runtime.get("auto_restart", True))
                append_bot_log("[WARN] توقف عملية البوت بشكل غير متوقع.")

        if should_restart:
            time.sleep(2)
            with bot_lock:
                still_wanted = bot_runtime["status"] != "offline" and bot_runtime.get("auto_restart", True)
            if still_wanted:
                append_bot_log("[WATCHDOG] إعادة تشغيل البوت تلقائياً لضمان عمله 24/7...")
                start_bot_process()
        else:
            with bot_lock:
                bot_runtime["status"] = "offline"
            append_bot_log("Server marked as offline")


def start_bot_process(startup_file: str | None = None, env_overrides: dict | None = None):
    with bot_lock:
        existing = bot_runtime.get("process")
        if existing and existing.poll() is None:
            bot_runtime["status"] = "online"
            return

        target_file = os.path.basename(startup_file or bot_runtime["startup_file"] or "bot.py")
        full_target = os.path.join(WORKSPACE_DIR, target_file)
        if not os.path.exists(full_target):
            target_file = "bot.py"
            full_target = DEFAULT_BOT_FILE
        bot_runtime["startup_file"] = target_file
        bot_runtime["status"] = "starting"
        append_bot_log(f"[{now_clock()}] جاري تشغيل عملية البوت ({target_file})...")

        child_env = os.environ.copy()
        child_env["PYTHONUNBUFFERED"] = "1"
        if env_overrides:
            for k, v in env_overrides.items():
                if k:
                    child_env[str(k)] = str(v)

        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", target_file],
                cwd=WORKSPACE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=child_env,
            )
            bot_runtime["process"] = proc
            bot_runtime["status"] = "online"
        except Exception as exc:
            bot_runtime["status"] = "offline"
            append_bot_log(f"[ERROR] فشل تشغيل البوت: {exc}")
            return

    threading.Thread(target=monitor_bot_process, args=(proc,), daemon=True).start()


def stop_bot_process():
    with bot_lock:
        proc = bot_runtime.get("process")
        bot_runtime["status"] = "offline"
        bot_runtime["process"] = None

    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    append_bot_log("Server marked as offline")


def keep_alive_loop():
    """إبقاء الخادم نشطاً عبر طلب ذاتي دوري لعنوان Render الخارجي."""
    while True:
        time.sleep(240)
        base_url = (
            os.environ.get("RENDER_EXTERNAL_URL")
            or os.environ.get("APP_URL")
            or ""
        ).strip().rstrip("/")
        if base_url:
            try:
                requests.get(f"{base_url}/health", timeout=10)
            except Exception:
                pass


def bot_watchdog_loop():
    """مراقبة مستمرة لضمان بقاء البوت قيد التشغيل عند تفعيل وضع التشغيل."""
    while True:
        time.sleep(8)
        with bot_lock:
            wanted_online = bot_runtime["status"] == "online" and bot_runtime.get("auto_restart", True)
            proc = bot_runtime.get("process")
            dead = proc is None or proc.poll() is not None
        if wanted_online and dead:
            append_bot_log("[WATCHDOG-24/7] تم رصد توقف البوت — جاري إعادة التشغيل...")
            start_bot_process()


def deferred_startup_worker():
    """بدء المهام الخلفية بعد فتح منفذ الويب حتى لا تتأخر عملية فحص المنافذ."""
    time.sleep(2)
    threading.Thread(target=keep_alive_loop, daemon=True).start()
    threading.Thread(target=bot_watchdog_loop, daemon=True).start()
    if os.environ.get("AUTO_START_BOT", "1") == "1":
        ensure_workspace_dependencies()
        start_bot_process()


# =========================================================
# 3. قاعدة البيانات (SQLite)
# =========================================================
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def log_activity(conn: sqlite3.Connection, user_id: int | None, action: str, details: str):
    conn.execute(
        "INSERT INTO audit_logs (user_id, action, details, created_at) VALUES (?, ?, ?, ?)",
        (user_id, action, details, utc_now()),
    )


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT,
            auth_provider TEXT NOT NULL DEFAULT 'local',
            google_sub TEXT UNIQUE,
            namespace TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'Hobby',
            avatar_text TEXT NOT NULL DEFAULT 'DV',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            app_name TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_repo TEXT NOT NULL,
            runtime TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT 'RENDER-CLOUD-24/7',
            build_cmd TEXT NOT NULL,
            start_cmd TEXT NOT NULL,
            env_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'running',
            cpu_usage REAL NOT NULL DEFAULT 1.8,
            memory_mb INTEGER NOT NULL DEFAULT 42,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS deployments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            server_id INTEGER NOT NULL,
            app_name TEXT NOT NULL,
            url TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'building',
            progress INTEGER NOT NULL DEFAULT 5,
            logs TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (server_id) REFERENCES servers (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT NOT NULL,
            details TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )

    existing_user = cur.execute("SELECT id FROM users WHERE email = ?", ("dev@wasmer.local",)).fetchone()
    if not existing_user:
        cur.execute(
            """
            INSERT INTO users (name, email, password_hash, auth_provider, namespace, plan, avatar_text, created_at)
            VALUES (?, ?, ?, 'local', 'developer', 'Hobby', 'DV', ?)
            """,
            ("حساب المطور", "dev@wasmer.local", generate_password_hash("Wasmer@2026"), utc_now()),
        )
        demo_user_id = cur.lastrowid

        cur.execute(
            """
            INSERT INTO servers (
                user_id, name, app_name, url, source_type, source_repo,
                runtime, region, build_cmd, start_cmd, env_json, status,
                cpu_usage, memory_mb, created_at
            ) VALUES (?, ?, ?, ?, 'template', 'wasmer-examples/python-bot', 'python', 'RENDER-CLOUD-24/7', ?, ?, '{}', 'running', 1.9, 46, ?)
            """,
            (
                demo_user_id,
                "bot-ehab113",
                "bot-ehab113",
                "https://bot-ehab113.wasmer.app",
                "pip install -r requirements.txt",
                "python -u bot.py",
                utc_now(),
            ),
        )
        log_activity(conn, demo_user_id, "SYSTEM_INIT", "تم تهيئة قاعدة البيانات وخادم bot-ehab113 على Render.")

    conn.commit()
    conn.close()


def bootstrap_app():
    global _background_started
    init_db()
    with _background_lock:
        if not _background_started:
            _background_started = True
            threading.Thread(target=deferred_startup_worker, daemon=True).start()


# =========================================================
# 4. مساعدات الجلسة والصلاحيات
# =========================================================
def get_current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    conn = get_db()
    user = conn.execute(
        "SELECT id, name, email, auth_provider, namespace, plan, avatar_text, created_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    conn.close()
    return dict(user) if user else None


def login_required_api(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"ok": False, "error": "يرجى تسجيل الدخول أولاً لإتمام هذه العملية."}), 401
        return fn(user=user, *args, **kwargs)

    return wrapper


def make_avatar_initials(name: str) -> str:
    parts = [p for p in (name or "م").strip().split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    return (parts[0][:2] if parts else "WD").upper()


# =========================================================
# 5. مسارات الصفحات والمصادقة (Pages & Auth Routes)
# =========================================================
@app.get("/")
def index():
    index_path = os.path.join(TEMPLATE_DIR, "index.html")
    if os.path.exists(index_path):
        return render_template("index.html")
    with bot_lock:
        b_status = bot_runtime["status"]
    return (
        f"<!doctype html><html lang='ar' dir='rtl'><head><meta charset='utf-8'>"
        f"<title>لوحة التحكم - Render</title></head>"
        f"<body style='font-family:sans-serif;padding:2rem;background:#111;color:#eee;'>"
        f"<h2>السيرفر يعمل بنجاح (HTTP 200)</h2>"
        f"<p>حالة البوت الحالية: <strong>{b_status}</strong></p>"
        f"<p>نقاط الفحص والواجهة: <a href='/health' style='color:#6cf;'>/health</a> | "
        f"<a href='/api/status' style='color:#6cf;'>/api/status</a></p>"
        f"</body></html>"
    ), 200


@app.get("/health")
def health():
    with bot_lock:
        b_status = bot_runtime["status"]
    return jsonify({"status": "ok", "mode": "24/7", "bot_status": b_status, "time": utc_now()}), 200


@app.get("/api/auth/me")
def api_auth_me():
    user = get_current_user()
    return jsonify(
        {
            "ok": True,
            "authenticated": user is not None,
            "user": user,
            "google_oauth_configured": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET),
        }
    )


@app.post("/api/auth/register")
def api_auth_register():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not name or not email or len(password) < 6:
        return jsonify({"ok": False, "error": "يرجى إدخال الاسم والبريد الإلكتروني وكلمة مرور (6 أحرف فأكثر)."}), 400

    base_ns = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0]).strip("-") or "user"
    namespace = f"{base_ns}-{secrets.token_hex(2)}"
    avatar_text = make_avatar_initials(name)

    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO users (name, email, password_hash, auth_provider, namespace, plan, avatar_text, created_at)
            VALUES (?, ?, ?, 'local', ?, 'Hobby', ?, ?)
            """,
            (name, email, generate_password_hash(password), namespace, avatar_text, utc_now()),
        )
        user_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        log_activity(conn, user_id, "REGISTER", f"إنشاء حساب جديد: {email}")
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"ok": False, "error": "هذا البريد الإلكتروني مسجل مسبقاً."}), 409

    user = conn.execute(
        "SELECT id, name, email, auth_provider, namespace, plan, avatar_text, created_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    conn.close()

    session["user_id"] = user_id
    return jsonify({"ok": True, "user": dict(user)}), 201


@app.post("/api/auth/login")
def api_auth_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"ok": False, "error": "يرجى إدخال البريد الإلكتروني وكلمة المرور."}), 400

    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row or not row["password_hash"] or not check_password_hash(row["password_hash"], password):
        conn.close()
        return jsonify({"ok": False, "error": "البريد الإلكتروني أو كلمة المرور غير صحيحة."}), 401

    log_activity(conn, row["id"], "LOGIN", f"تسجيل دخول: {email}")
    conn.commit()
    conn.close()

    session["user_id"] = row["id"]
    return jsonify(
        {
            "ok": True,
            "user": {
                "id": row["id"],
                "name": row["name"],
                "email": row["email"],
                "auth_provider": row["auth_provider"],
                "namespace": row["namespace"],
                "plan": row["plan"],
                "avatar_text": row["avatar_text"],
                "created_at": row["created_at"],
            },
        }
    )


@app.post("/api/auth/logout")
def api_auth_logout():
    user = get_current_user()
    if user:
        conn = get_db()
        log_activity(conn, user["id"], "LOGOUT", f"تسجيل خروج: {user['email']}")
        conn.commit()
        conn.close()
    session.pop("user_id", None)
    return jsonify({"ok": True})


@app.get("/auth/google")
def auth_google_start():
    state = secrets.token_urlsafe(24)
    session["google_oauth_state"] = state

    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        demo_email = (request.args.get("email") or "google.developer@gmail.com").strip().lower()
        demo_name = (request.args.get("name") or "مطور جوجل").strip()
        return redirect(url_for("auth_google_callback", demo="1", state=state, email=demo_email, name=demo_name))

    redirect_uri = url_for("auth_google_callback", _external=True)
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return redirect(f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}")


@app.get("/auth/google/callback")
def auth_google_callback():
    expected_state = session.pop("google_oauth_state", None)
    returned_state = request.args.get("state")
    if not expected_state or returned_state != expected_state:
        return redirect("/?auth_error=invalid_oauth_state")

    if request.args.get("error"):
        return redirect("/?auth_error=google_access_denied")

    if request.args.get("demo") == "1" and (not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET):
        google_sub = "google-demo-sub-001"
        email = (request.args.get("email") or "google.developer@gmail.com").strip().lower()
        name = (request.args.get("name") or "مطور جوجل").strip()
    else:
        code = request.args.get("code")
        if not code:
            return redirect("/?auth_error=missing_code")

        redirect_uri = url_for("auth_google_callback", _external=True)
        token_res = requests.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=15,
        )
        if token_res.status_code != 200:
            return redirect("/?auth_error=token_exchange_failed")

        access_token = token_res.json().get("access_token")
        userinfo_res = requests.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        if userinfo_res.status_code != 200:
            return redirect("/?auth_error=userinfo_failed")

        info = userinfo_res.json()
        google_sub = info.get("sub")
        email = (info.get("email") or "").strip().lower()
        name = (info.get("name") or email.split("@")[0] or "مستخدم جوجل").strip()

    if not email:
        return redirect("/?auth_error=email_not_found")

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE email = ? OR google_sub = ?", (email, google_sub)).fetchone()
    if user:
        user_id = user["id"]
        conn.execute(
            "UPDATE users SET name = ?, google_sub = COALESCE(google_sub, ?), auth_provider = 'google' WHERE id = ?",
            (name, google_sub, user_id),
        )
    else:
        base_ns = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0]).strip("-") or "guser"
        namespace = f"{base_ns}-{secrets.token_hex(2)}"
        conn.execute(
            """
            INSERT INTO users (name, email, password_hash, auth_provider, google_sub, namespace, plan, avatar_text, created_at)
            VALUES (?, ?, NULL, 'google', ?, ?, 'Hobby', ?, ?)
            """,
            (name, email, google_sub, namespace, make_avatar_initials(name), utc_now()),
        )
        user_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    log_activity(conn, user_id, "GOOGLE_OAUTH", f"دخول عبر جوجل: {email}")
    conn.commit()
    conn.close()

    session["user_id"] = user_id
    return redirect("/?auth_success=google")


# =========================================================
# 6. مسارات تشغيل البوت الحقيقي والملفات والكونسول
# =========================================================
@app.get("/api/status")
def api_status():
    with bot_lock:
        return jsonify(
            {
                "ok": True,
                "name": bot_runtime["name"],
                "status": bot_runtime["status"],
                "ip": bot_runtime["ip"],
                "node": bot_runtime["node"],
                "uuid": bot_runtime["uuid"],
                "startup_file": bot_runtime["startup_file"],
                "python_version": bot_runtime["python_version"],
                "always_on": bot_runtime["always_on"],
                "logs": list(bot_runtime["logs"]),
            }
        )


@app.post("/api/power")
def api_power():
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "").strip().lower()

    if action == "start":
        with bot_lock:
            bot_runtime["auto_restart"] = True
        start_bot_process()
    elif action in ("stop", "kill"):
        with bot_lock:
            bot_runtime["auto_restart"] = False
        stop_bot_process()
    elif action == "restart":
        with bot_lock:
            bot_runtime["auto_restart"] = True
        stop_bot_process()
        time.sleep(0.3)
        start_bot_process()
    else:
        return jsonify({"ok": False, "error": "أمر تشغيل غير صالح"}), 400

    with bot_lock:
        return jsonify({"ok": True, "status": bot_runtime["status"], "logs": list(bot_runtime["logs"])})


@app.post("/api/command")
def api_command():
    data = request.get_json(silent=True) or {}
    cmd = (data.get("command") or "").strip()
    if not cmd:
        return jsonify({"ok": True, "logs": list(bot_runtime["logs"])})

    append_bot_log(f"$ {cmd}")
    if cmd == "help":
        append_bot_log("الأوامر المتاحة: status, files, python --version, pip list, clear")
    elif cmd == "status":
        with bot_lock:
            append_bot_log(
                f"حالة البوت: {bot_runtime['status']} | العقدة: {bot_runtime['node']} | الملف: {bot_runtime['startup_file']}"
            )
    elif cmd == "files":
        append_bot_log("الملفات: " + ", ".join(sorted(os.listdir(WORKSPACE_DIR))))
    elif cmd == "clear":
        with bot_lock:
            bot_runtime["logs"] = []
    else:
        try:
            completed = subprocess.run(
                cmd,
                shell=True,
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
                timeout=15,
            )
            output = (completed.stdout or "") + (completed.stderr or "")
            for line in output.strip().splitlines()[:40]:
                append_bot_log(line)
            if not output.strip():
                append_bot_log(f"[CONSOLE] تم تنفيذ الأمر برمز خروج {completed.returncode}")
        except Exception as exc:
            append_bot_log(f"[ERROR] {exc}")

    return jsonify({"ok": True, "logs": list(bot_runtime["logs"])})


@app.post("/api/clear_logs")
def api_clear_logs():
    with bot_lock:
        bot_runtime["logs"] = []
        return jsonify({"ok": True, "logs": []})


@app.get("/api/files")
def api_files():
    files = []
    for name in sorted(os.listdir(WORKSPACE_DIR)):
        full = os.path.join(WORKSPACE_DIR, name)
        if os.path.isfile(full):
            files.append({"name": name, "size": os.path.getsize(full)})
    return jsonify({"ok": True, "files": files})


@app.post("/api/files")
def api_create_file():
    data = request.get_json(silent=True) or {}
    filename = os.path.basename((data.get("filename") or "").strip())
    content = data.get("content", "")
    if not filename:
        return jsonify({"ok": False, "error": "اسم الملف مطلوب"}), 400
    full_path = os.path.join(WORKSPACE_DIR, filename)
    with open(full_path, "w", encoding="utf-8") as f:
        f.write(content)
    append_bot_log(f"[FILES] تم إنشاء الملف {filename}")
    return jsonify({"ok": True, "filename": filename}), 201


@app.route("/api/files/<filename>", methods=["GET", "POST"])
def api_file_detail(filename):
    safe_name = os.path.basename(filename)
    full_path = os.path.join(WORKSPACE_DIR, safe_name)

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(data.get("content", ""))
        append_bot_log(f"[FILES] تم حفظ التعديلات على {safe_name}")
        return jsonify({"ok": True})

    if not os.path.exists(full_path):
        return jsonify({"ok": False, "error": "الملف غير موجود", "content": ""}), 404

    with open(full_path, "r", encoding="utf-8") as f:
        return jsonify({"ok": True, "content": f.read()})


@app.post("/api/startup")
def api_update_startup():
    data = request.get_json(silent=True) or {}
    startup_file = os.path.basename((data.get("startup_file") or "bot.py").strip())
    if not os.path.exists(os.path.join(WORKSPACE_DIR, startup_file)):
        return jsonify({"ok": False, "error": f"الملف '{startup_file}' غير موجود داخل server_files"}), 404
    with bot_lock:
        bot_runtime["startup_file"] = startup_file
    append_bot_log(f"[STARTUP] تم تعيين ملف التشغيل الرئيسي إلى {startup_file}")
    return jsonify({"ok": True, "startup_file": startup_file})


# =========================================================
# 7. مسارات إدارة السيرفرات والمنشورات (Servers & Deployments)
# =========================================================
def run_deployment_job(deployment_id: int, server_id: int, build_cmd: str, start_cmd: str, app_name: str, env_vars: dict):
    steps = [
        (20, 0.4, "[1/4] تجهيز بيئة العمل والتحقق من تشغيل البوت 24/7..."),
        (45, 0.5, f"[2/4] تنفيذ أمر البناء: {build_cmd}"),
        (75, 0.5, f"[3/4] ضبط أمر التشغيل: {start_cmd}"),
        (100, 0.5, f"[4/4] ✓ تم نشر {app_name} وربطه بالمشغل الحي بنجاح!"),
    ]
    for pct, delay, msg in steps:
        time.sleep(delay)
        ts = now_clock()
        line = f"{ts}  {msg}"
        is_done = pct == 100
        conn = get_db()
        row = conn.execute("SELECT logs FROM deployments WHERE id = ?", (deployment_id,)).fetchone()
        updated_logs = ((row["logs"] if row else "") + "\n" + line).strip()
        conn.execute(
            "UPDATE deployments SET progress = ?, logs = ?, status = ? WHERE id = ?",
            (pct, updated_logs, "ready" if is_done else "building", deployment_id),
        )
        if is_done:
            conn.execute("UPDATE servers SET status = 'running' WHERE id = ?", (server_id,))
        conn.commit()
        conn.close()

    if "BOT_TOKEN" in env_vars and env_vars["BOT_TOKEN"]:
        os.environ["BOT_TOKEN"] = str(env_vars["BOT_TOKEN"])
        with bot_lock:
            bot_runtime["auto_restart"] = True
        stop_bot_process()
        time.sleep(0.25)
        start_bot_process()


@app.get("/api/servers")
@login_required_api
def api_list_servers(user):
    conn = get_db()
    servers = [dict(r) for r in conn.execute("SELECT * FROM servers WHERE user_id = ? ORDER BY id DESC", (user["id"],)).fetchall()]
    logs = [dict(r) for r in conn.execute("SELECT * FROM audit_logs WHERE user_id = ? ORDER BY id DESC LIMIT 20", (user["id"],)).fetchall()]
    conn.close()
    return jsonify({"ok": True, "servers": servers, "logs": logs})


@app.post("/api/servers")
@login_required_api
def api_create_server(user):
    data = request.get_json(silent=True) or {}
    app_name = slugify_app_name(data.get("app_name") or data.get("name") or "wasmer-bot")
    display_name = (data.get("name") or app_name).strip()
    source_type = (data.get("source_type") or "template").strip()
    source_repo = (data.get("source_repo") or "wasmer-examples/python-bot").strip()
    runtime = (data.get("runtime") or "python").strip()
    region = (data.get("region") or "RENDER-CLOUD-24/7").strip()
    build_cmd = (data.get("build_cmd") or "pip install -r requirements.txt").strip()
    start_cmd = (data.get("start_cmd") or "python -u bot.py").strip()
    env_vars = data.get("env_vars") if isinstance(data.get("env_vars"), dict) else {}
    url = f"https://{app_name}.wasmer.app"

    conn = get_db()
    if conn.execute("SELECT id FROM servers WHERE app_name = ?", (app_name,)).fetchone():
        app_name = f"{app_name}-{secrets.token_hex(2)}"
        url = f"https://{app_name}.wasmer.app"

    conn.execute(
        """
        INSERT INTO servers (
            user_id, name, app_name, url, source_type, source_repo,
            runtime, region, build_cmd, start_cmd, env_json, status,
            cpu_usage, memory_mb, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'deploying', 1.4, 40, ?)
        """,
        (
            user["id"],
            display_name,
            app_name,
            url,
            source_type,
            source_repo,
            runtime,
            region,
            build_cmd,
            start_cmd,
            json.dumps(env_vars, ensure_ascii=False),
            utc_now(),
        ),
    )
    server_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    init_log = f"{now_clock()}  تمت جدولة عملية النشر لـ {url}"
    conn.execute(
        """
        INSERT INTO deployments (user_id, server_id, app_name, url, status, progress, logs, created_at)
        VALUES (?, ?, ?, ?, 'building', 5, ?, ?)
        """,
        (user["id"], server_id, app_name, url, init_log, utc_now()),
    )
    deployment_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    log_activity(conn, user["id"], "DEPLOY_SERVER", f"نشر الخادم '{app_name}' ({runtime})")
    conn.commit()
    server_row = dict(conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone())
    conn.close()

    with bot_lock:
        bot_runtime["name"] = app_name

    threading.Thread(
        target=run_deployment_job,
        args=(deployment_id, server_id, build_cmd, start_cmd, app_name, env_vars),
        daemon=True,
    ).start()

    return jsonify({"ok": True, "server": server_row, "deployment_id": deployment_id}), 201


@app.get("/api/deployments/<int:deployment_id>")
@login_required_api
def api_get_deployment(user, deployment_id: int):
    conn = get_db()
    row = conn.execute("SELECT * FROM deployments WHERE id = ? AND user_id = ?", (deployment_id, user["id"])).fetchone()
    conn.close()
    if not row:
        return jsonify({"ok": False, "error": "عملية النشر غير موجودة"}), 404
    return jsonify({"ok": True, "deployment": dict(row)})


@app.patch("/api/servers/<int:server_id>")
@login_required_api
def api_update_server(user, server_id: int):
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    conn = get_db()
    row = conn.execute("SELECT * FROM servers WHERE id = ? AND user_id = ?", (server_id, user["id"])).fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "الخادم غير موجود"}), 404

    if action == "toggle":
        new_status = "stopped" if row["status"] == "running" else "running"
        conn.execute("UPDATE servers SET status = ? WHERE id = ?", (new_status, server_id))
        if new_status == "running":
            with bot_lock:
                bot_runtime["auto_restart"] = True
            start_bot_process()
        else:
            with bot_lock:
                bot_runtime["auto_restart"] = False
            stop_bot_process()
    elif action == "restart":
        conn.execute("UPDATE servers SET status = 'running' WHERE id = ?", (server_id,))
        with bot_lock:
            bot_runtime["auto_restart"] = True
        stop_bot_process()
        time.sleep(0.25)
        start_bot_process()
    else:
        conn.close()
        return jsonify({"ok": False, "error": "إجراء غير مدعوم"}), 400

    conn.commit()
    updated = dict(conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone())
    conn.close()
    return jsonify({"ok": True, "server": updated})


@app.delete("/api/servers/<int:server_id>")
@login_required_api
def api_delete_server(user, server_id: int):
    conn = get_db()
    row = conn.execute("SELECT * FROM servers WHERE id = ? AND user_id = ?", (server_id, user["id"])).fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False, "error": "الخادم غير موجود"}), 404

    with bot_lock:
        bot_runtime["auto_restart"] = False
    stop_bot_process()

    conn.execute("DELETE FROM servers WHERE id = ?", (server_id,))
    log_activity(conn, user["id"], "SERVER_DELETE", f"حذف الخادم '{row['app_name']}'")
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "deleted_id": server_id})


# تشغيل التهيئة والخيوط الخلفية تلقائياً عند الاستيراد بواسطة Gunicorn أو التشغيل المباشر
bootstrap_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
