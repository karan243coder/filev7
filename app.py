#!/usr/bin/env python3
"""
FileDrop - Simple, fast file sharing website.
Upload any file, photo or PDF in original quality.
No signup. No jhamela. Just upload and share the link.
"""
import os
import json
import time
import secrets
import string
import zipfile
import mimetypes
import threading
import hmac
import hashlib
import base64
from datetime import datetime, timezone, timedelta
from pathlib import Path
from collections import defaultdict

from flask import Flask, request, jsonify, send_file, send_from_directory, abort
try:
    from flask_cors import CORS
except ImportError:
    CORS = None

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
STATIC_DIR = BASE_DIR / "static"
# Backend-only mode: static folder may not exist on Render, that is OK
STATIC_EXISTS = STATIC_DIR.exists()
UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
if CORS:
    CORS(app, resources={r"/api/*": {"origins": "*"}})

# Frontend URL (Netlify) - set this env var on Render after frontend deploy
FRONTEND_URL = os.environ.get("FRONTEND_URL", "").rstrip("/")

@app.after_request
def add_perf_headers(response):
    # keep connections alive for faster repeat transfers
    response.headers["Connection"] = "keep-alive"
    return response


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response
# 2 GB max per request
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024

# ============================================================
# VIDEO CALL SIGNALING (WebRTC) — server sirf messages relay karta hai
# Video/audio kabhi server se nahi guzarta -> P2P + end-to-end encrypted
# ============================================================
CALL_ROOMS = {}                    # room_id -> {"created": ts, "peers": {}, "msgs": []}
CALL_LOCK = threading.Lock()
CALL_TTL = 2 * 60 * 60             # 2 hours
CALL_MSG_LIMIT = 300               # per room message buffer


ALLOWED_EXPIRY = {
    "300": 300,            # 5 minutes  (fast, auto-delete)
    "600": 600,            # 10 minutes (fast, auto-delete)
    "1800": 1800,          # 30 minutes
    "3600": 3600,          # 1 hour
    "86400": 86400,        # 24 hours
    "604800": 604800,      # 7 days
    "2592000": 2592000,    # 30 days
}
DEFAULT_EXPIRY = os.environ.get("DEFAULT_EXPIRY", "600")  # 10 min default


def generate_code(length=8):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def meta_path(code):
    return UPLOAD_DIR / code / "meta.json"


def load_meta(code):
    p = meta_path(code)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_meta(code, meta):
    folder = UPLOAD_DIR / code
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


def is_expired(meta):
    try:
        exp = datetime.fromisoformat(meta["expires_at"])
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) > exp
    except Exception:
        return False


def delete_code(code):
    folder = UPLOAD_DIR / code
    if folder.exists():
        # simple recursive delete
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def cleanup_expired():
    if not UPLOAD_DIR.exists():
        return
    for folder in UPLOAD_DIR.iterdir():
        if folder.is_dir():
            meta = load_meta(folder.name)
            if meta and is_expired(meta):
                delete_code(folder.name)


@app.route("/")
def index():
    if STATIC_EXISTS:
        return send_from_directory(str(STATIC_DIR), "index.html")
    return jsonify({"status": "ok", "service": "FileDrop Backend", "message": "Backend is running. Frontend is on Netlify."})


@app.route("/d/<code>")
def download_page(code):
    if STATIC_EXISTS:
        return send_from_directory(str(STATIC_DIR), "download.html")
    return jsonify({"error": "Frontend is on Netlify. Use FRONTEND_URL/d/" + code})


# ---------------- ICE (STUN / TURN) ----------------

@app.route("/api/call/ice")
def call_ice():
    """
    Frontend ko ICE servers deta hai.
    TURN credentials server par safe rehte hain (browser me hardcode nahi).
    Time-limited credentials (coturn REST API / Metered compatible).
    """
    servers = [
        {"urls": ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"]},
        {"urls": ["stun:global.stun.twilio.com:3478"]},
    ]

    turn_url = os.environ.get("TURN_URL", "").strip()      # e.g. turn:global.relay.metered.ca:80,turns:...
    turn_secret = os.environ.get("TURN_SECRET", "").strip()  # HMAC secret (coturn static-auth-secret)

    # Simple static mode (Metered dashboard deta hai username + credential)
    turn_user = os.environ.get("TURN_USERNAME", "").strip()
    turn_pass = os.environ.get("TURN_CREDENTIAL", "").strip()

    if turn_url and turn_secret:
        # time-limited HMAC credentials (expires in 2 hours)
        ttl = 7200
        username = str(int(time.time()) + ttl)
        digest = hmac.new(turn_secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
        credential = base64.b64encode(digest).decode("utf-8")
        urls = [u.strip() for u in turn_url.split(",") if u.strip()]
        servers.append({"urls": urls, "username": username, "credential": credential})
    elif turn_url and turn_user and turn_pass:
        urls = [u.strip() for u in turn_url.split(",") if u.strip()]
        servers.append({"urls": urls, "username": turn_user, "credential": turn_pass})

    has_turn = len(servers) > 2
    return jsonify({"iceServers": servers, "turn": has_turn})


# ---------------- CALL ROUTES ----------------

def _call_gc():
    now = time.time()
    dead = [k for k, v in CALL_ROOMS.items() if now - v["created"] > CALL_TTL]
    for k in dead:
        CALL_ROOMS.pop(k, None)


def _call_room(room_id):
    with CALL_LOCK:
        _call_gc()
        room = CALL_ROOMS.get(room_id)
        if room is None:
            room = {"created": time.time(), "peers": {}, "msgs": [], "seq": 0}
            CALL_ROOMS[room_id] = room
        return room


@app.route("/api/call/new", methods=["POST"])
def call_new():
    """Naya call room banao. Host yahi link share karta hai."""
    room_id = generate_code(10)
    room = _call_room(room_id)
    room["peers"]["host"] = {"joined": time.time(), "last_seen": time.time()}
    return jsonify({"room": room_id}), 201


@app.route("/api/call/<room_id>/join", methods=["POST"])
def call_join(room_id):
    """Dusra banda room join karta hai (guest role)."""
    room = _call_room(room_id)
    with CALL_LOCK:
        if "guest" in room["peers"] and time.time() - room["peers"]["guest"]["last_seen"] > 120:
            room["peers"].pop("guest", None)
        if "guest" in room["peers"]:
            return jsonify({"ok": True, "role": "guest", "taken": True, "peers": list(room["peers"])})
        room["peers"]["guest"] = {"joined": time.time(), "last_seen": time.time()}
    return jsonify({"ok": True, "role": "guest", "taken": False, "peers": list(room["peers"])})


@app.route("/api/call/<room_id>/poll")
def call_poll(room_id):
    """Long-poll: naye messages + peer status lao (since = last seq)."""
    try:
        since = int(request.args.get("since", "0"))
    except ValueError:
        since = 0
    role = request.args.get("role", "host")
    timeout = min(float(request.args.get("wait", "25")), 25.0)
    deadline = time.time() + timeout

    while True:
        room = CALL_ROOMS.get(room_id)
        if room is None:
            return jsonify({"error": "Call ended."}), 404
        with CALL_LOCK:
            if role in room["peers"]:
                room["peers"][role]["last_seen"] = time.time()
            msgs = [m for m in room["msgs"] if m["seq"] > since]
            peers = list(room["peers"].keys())
            last_seq = room["seq"]
        # IMPORTANT: last_seq = last DELIVERED message ka seq (room ka latest nahi!)
        # Warna client beech ke messages skip kar deta hai (answer chhoot jata hai)
        effective_seq = msgs[-1]["seq"] if msgs else since
        if msgs:
            return jsonify({"messages": msgs, "peers": peers, "last_seq": effective_seq})
        if time.time() >= deadline:
            return jsonify({"messages": [], "peers": peers, "last_seq": effective_seq})
        time.sleep(0.35)


@app.route("/api/call/<room_id>/send", methods=["POST"])
def call_send(room_id):
    """Signal message bhejo (offer/answer/ice/hangup). Server sirf relay karta hai."""
    data = request.get_json(silent=True) or {}
    frm = data.get("from")
    to = data.get("to")
    kind = data.get("type")
    payload = data.get("payload")
    if frm not in ("host", "guest") or not kind:
        return jsonify({"error": "Bad request."}), 400
    room = CALL_ROOMS.get(room_id)
    if room is None:
        return jsonify({"error": "Call ended."}), 404
    with CALL_LOCK:
        room["seq"] += 1
        room["msgs"].append({
            "seq": room["seq"],
            "from": frm,
            "to": to,
            "type": kind,
            "payload": payload,
            "ts": time.time(),
        })
        if len(room["msgs"]) > CALL_MSG_LIMIT:
            room["msgs"] = room["msgs"][-CALL_MSG_LIMIT:]
    return jsonify({"ok": True, "seq": room["seq"]})


@app.route("/api/call/<room_id>/leave", methods=["POST"])
def call_leave(room_id):
    data = request.get_json(silent=True) or {}
    role = data.get("role")
    room = CALL_ROOMS.get(room_id)
    if room:
        with CALL_LOCK:
            room["peers"].pop(role, None)
            room["seq"] += 1
            room["msgs"].append({
                "seq": room["seq"], "from": role, "to": None,
                "type": "leave", "payload": None, "ts": time.time(),
            })
    return jsonify({"ok": True})


@app.route("/api/call/<room_id>/end", methods=["POST"])
def call_end(room_id):
    if CALL_ROOMS.pop(room_id, None):
        return jsonify({"ok": True, "ended": True})
    return jsonify({"ok": True, "ended": False})


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "service": "FileDrop"})


@app.route("/api/upload", methods=["POST"])
def upload():
    cleanup_expired()

    if "files" not in request.files:
        return jsonify({"error": "No files uploaded."}), 400

    files = request.files.getlist("files")
    files = [f for f in files if f.filename]

    if not files:
        return jsonify({"error": "No files selected."}), 400

    expiry_key = request.form.get("expiry", "604800")
    expiry_seconds = ALLOWED_EXPIRY.get(expiry_key, ALLOWED_EXPIRY.get(DEFAULT_EXPIRY, 600))

    # Generate unique code
    for _ in range(10):
        code = generate_code(8)
        if not (UPLOAD_DIR / code).exists():
            break
    else:
        code = generate_code(12)

    folder = UPLOAD_DIR / code
    folder.mkdir(parents=True, exist_ok=True)

    saved_files = []
    total_size = 0

    for i, f in enumerate(files):
        original_name = f.filename
        # Save with index prefix to avoid name collisions, keep bytes 100% original
        safe_name = f"{i:03d}_{original_name}"
        # Prevent path traversal
        safe_name = safe_name.replace("/", "_").replace("\\", "_")
        dest = folder / safe_name
        # Fast save: stream in chunks (no full-file memory copy)
        with open(dest, "wb") as out:
            while True:
                chunk = f.stream.read(1024 * 1024)  # 1 MB chunks
                if not chunk:
                    break
                out.write(chunk)
        size = dest.stat().st_size
        total_size += size
        saved_files.append({
            "index": i,
            "name": original_name,
            "stored_name": safe_name,
            "size": size,
            "content_type": f.content_type or "application/octet-stream",
        })

    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expiry_seconds)
    meta = {
        "code": code,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": expires_at.isoformat(),
        "expiry_seconds": expiry_seconds,
        "total_size": total_size,
        "files": saved_files,
    }
    save_meta(code, meta)

    base_url = request.host_url.rstrip("/")
    frontend_base = FRONTEND_URL or base_url
    link = f"{frontend_base}/d/{code}"

    return jsonify({
        "code": code,
        "link": link,
        "expires_at": meta["expires_at"],
        "expiry_seconds": expiry_seconds,
        "total_size": total_size,
        "files": [{"index": x["index"], "name": x["name"], "size": x["size"]} for x in saved_files],
    }), 201


@app.route("/api/info/<code>")
def info(code):
    cleanup_expired()
    meta = load_meta(code)
    if not meta:
        return jsonify({"error": "Link not found or expired."}), 404
    if is_expired(meta):
        delete_code(code)
        return jsonify({"error": "Link expired."}), 404

    base_url = request.host_url.rstrip("/")
    return jsonify({
        "code": code,
        "created_at": meta["created_at"],
        "expires_at": meta["expires_at"],
        "total_size": meta["total_size"],
        "files": [
            {
                "index": x["index"],
                "name": x["name"],
                "size": x["size"],
                "download_url": f"{base_url}/api/download/{code}/{x['index']}",
                "preview_url": f"{base_url}/api/preview/{code}/{x['index']}",
            }
            for x in meta["files"]
        ],
        "download_all_url": f"{base_url}/api/download/{code}",
    })


@app.route("/api/download/<code>")
def download_all(code):
    meta = load_meta(code)
    if not meta:
        return jsonify({"error": "Not found."}), 404
    if is_expired(meta):
        delete_code(code)
        return jsonify({"error": "Expired."}), 404

    folder = UPLOAD_DIR / code
    zip_path = folder / "download_all.zip"

    # Create ZIP with original filenames (no compression of images quality loss - ZIP stored)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as z:
        for x in meta["files"]:
            src = folder / x["stored_name"]
            if src.exists():
                # arcname = original filename, handle duplicates
                arcname = x["name"]
                # avoid duplicate arcname overwrite in zip
                if arcname in z.namelist():
                    arcname = f"{x['index']}_{arcname}"
                z.write(str(src), arcname=arcname)

    return send_file(
        str(zip_path),
        as_attachment=True,
        download_name=f"FileDrop_{code}.zip",
        mimetype="application/zip",
    )


@app.route("/api/download/<code>/<int:file_index>")
def download_single(code, file_index):
    meta = load_meta(code)
    if not meta:
        return jsonify({"error": "Not found."}), 404
    if is_expired(meta):
        delete_code(code)
        return jsonify({"error": "Expired."}), 404

    target = None
    for x in meta["files"]:
        if x["index"] == file_index:
            target = x
            break
    if not target:
        return jsonify({"error": "File not found."}), 404

    src = UPLOAD_DIR / code / target["stored_name"]
    if not src.exists():
        return jsonify({"error": "File missing."}), 404

    return send_file(
        str(src),
        as_attachment=True,
        download_name=target["name"],
        mimetype=target.get("content_type") or "application/octet-stream",
    )



def guess_mimetype(filename, fallback="application/octet-stream"):
    """Guess correct mimetype from extension so browser can preview inline."""
    mime, _ = mimetypes.guess_type(filename)
    return mime or fallback


@app.route("/api/preview/<code>/<int:file_index>")
def preview_single(code, file_index):
    """Serve file INLINE so browser can preview (image, PDF, video, audio, text)."""
    meta = load_meta(code)
    if not meta:
        return jsonify({"error": "Not found."}), 404
    if is_expired(meta):
        delete_code(code)
        return jsonify({"error": "Expired."}), 404

    target = None
    for x in meta["files"]:
        if x["index"] == file_index:
            target = x
            break
    if not target:
        return jsonify({"error": "File not found."}), 404

    src = UPLOAD_DIR / code / target["stored_name"]
    if not src.exists():
        return jsonify({"error": "File missing."}), 404

    mime = guess_mimetype(target["name"], target.get("content_type") or "application/octet-stream")
    # Inline = browser preview, NOT forced download
    response = send_file(
        str(src),
        as_attachment=False,
        download_name=target["name"],
        mimetype=mime,
    )
    response.headers["Content-Disposition"] = f'inline; filename="{target["name"]}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/api/burn/<code>", methods=["POST"])
def burn(code):
    """Delete the link + files immediately (used for one-time links)."""
    if not load_meta(code):
        return jsonify({"error": "Not found."}), 404
    delete_code(code)
    return jsonify({"status": "burned"})


@app.route("/api/delete/<code>", methods=["DELETE"])
def delete(code):
    if not load_meta(code):
        return jsonify({"error": "Not found."}), 404
    delete_code(code)
    return jsonify({"status": "deleted"})


@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": "File too large. Max 2 GB per upload."}), 413


def start_background_cleaner(interval=60):
    """Har 60 second me expired links delete karo (even if koi request na aaye)."""
    import threading
    def loop():
        while True:
            try:
                cleanup_expired()
            except Exception:
                pass
            time.sleep(interval)
    th = threading.Thread(target=loop, daemon=True)
    th.start()


# Start cleaner on import too (gunicorn me __main__ nahi chalta)
try:
    start_background_cleaner(60)
except Exception:
    pass


if __name__ == "__main__":
    cleanup_expired()
    # Bind to 0.0.0.0 for live preview
    port = int(os.environ.get("PORT", "5000"))
    print(f"FileDrop running on http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
