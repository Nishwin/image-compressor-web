# app.py
import os
import zipfile
import uuid
import threading
import time
import shutil

from dotenv import load_dotenv
load_dotenv()

from flask import (
    Flask, render_template, request, jsonify,
    send_file, redirect, url_for, flash, session,
)
from werkzeug.utils import secure_filename
from authlib.integrations.flask_client import OAuth

from compressor import compress_folder

# Allow OAuth over plain HTTP in local dev only
if os.environ.get("OAUTHLIB_INSECURE_TRANSPORT") == "1":
    os.environ["AUTHLIB_INSECURE_TRANSPORT"] = "1"

# ── App setup ────────────────────────────────────────────────────────────────

app = Flask(__name__)

_secret_key = os.environ.get("FLASK_SECRET_KEY")
if not _secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY is not set. "
        "Copy .env.example → .env and fill in a strong random key."
    )
app.secret_key = _secret_key
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_GB", "5")) * 1024 ** 3

# ── Google OAuth ─────────────────────────────────────────────────────────────

oauth = OAuth(app)
google = oauth.register(
    name="google",
    client_id=os.environ.get("GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)

def _env_list(name):
    return {v.strip().lower() for v in os.environ.get(name, "").split(",") if v.strip()}

ALLOWED_EMAILS  = _env_list("ALLOWED_EMAILS")
ALLOWED_DOMAINS = _env_list("ALLOWED_DOMAINS")

def is_allowed(user_info):
    """Only verified Google accounts on the allowlist may sign in."""
    email = (user_info.get("email") or "").lower()
    if not email or not user_info.get("email_verified"):
        return False
    if not ALLOWED_EMAILS and not ALLOWED_DOMAINS:
        return False  # fail closed when no allowlist is configured
    return email in ALLOWED_EMAILS or email.rsplit("@", 1)[-1] in ALLOWED_DOMAINS

@app.context_processor
def inject_user():
    return {"current_user": session.get("user")}

@app.route("/login")
def login():
    if not os.environ.get("GOOGLE_CLIENT_ID"):
        flash("Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env.")
        return redirect(url_for("index"))
    redirect_uri = url_for("auth_callback", _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route("/auth/google/callback")
def auth_callback():
    token = google.authorize_access_token()
    user_info = token.get("userinfo") or {}
    if not is_allowed(user_info):
        session.pop("user", None)
        flash("This Google account is not authorised to sign in.")
        return redirect(url_for("index"))
    session["user"] = {
        "name": user_info.get("name", "User"),
        "email": user_info.get("email", ""),
        "picture": user_info.get("picture", ""),
    }
    return redirect(url_for("index"))

@app.route("/logout")
def logout():
    session.pop("user", None)
    return redirect(url_for("index"))

# ── Config ───────────────────────────────────────────────────────────────────

UPLOAD_EXTENSIONS = {".zip"}
IMAGE_EXTENSIONS  = {".png", ".jpg", ".jpeg", ".webp"}

BASE_JOBS_DIR = os.path.join(os.getcwd(), "jobs")
os.makedirs(BASE_JOBS_DIR, exist_ok=True)

RETENTION_SECONDS = 24 * 60 * 60  # 24 hours

jobs      = {}
jobs_lock = threading.Lock()

STRENGTH_PRESETS = {
    "light":  {"default_quality": 90, "jpg_quality": 85, "png_quality": 95},
    "medium": {"default_quality": 80, "jpg_quality": 70, "png_quality": 90},
    "heavy":  {"default_quality": 50, "jpg_quality": 40, "png_quality": 60},
}

# ── Helpers ──────────────────────────────────────────────────────────────────

def safe_rmtree(path):
    if not path:
        return
    path = os.path.abspath(path)
    if not path.startswith(os.path.abspath(BASE_JOBS_DIR)):
        app.logger.warning("Refusing to delete path outside BASE_JOBS_DIR: %s", path)
        return
    if os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)

def make_progress_callback(job_id):
    def callback(current, total, filename):
        with jobs_lock:
            if job_id in jobs:
                jobs[job_id]["progress"] = {
                    "current": current,
                    "total": total,
                    "filename": filename,
                }
    return callback

def parse_target_size(resolution_str):
    if not resolution_str or resolution_str.lower() == "none":
        return None
    try:
        w, h = resolution_str.lower().split("x")
        return (int(w), int(h))
    except Exception:
        return None

# ── Background workers ───────────────────────────────────────────────────────

def worker_process(job_id, input_zip_path, work_dir,
                   output_format="webp", strength="medium",
                   compression_type="lossy", target_size=None):
    with jobs_lock:
        jobs[job_id]["status"] = "running"
        jobs[job_id]["log"] += "Worker started...\n"
    try:
        input_folder = os.path.join(work_dir, "input")
        os.makedirs(input_folder, exist_ok=True)

        with zipfile.ZipFile(input_zip_path, "r") as zip_ref:
            zip_ref.extractall(input_folder)
        with jobs_lock:
            jobs[job_id]["log"] += "Unzipped input.\n"

        output_folder = os.path.join(work_dir, "output")
        preset      = STRENGTH_PRESETS.get(strength, STRENGTH_PRESETS["medium"])
        use_lossless = compression_type == "lossless"

        stats = compress_folder(
            input_folder=input_folder,
            output_folder=output_folder,
            default_quality=preset["default_quality"],
            jpg_quality=preset["jpg_quality"],
            png_quality=preset["png_quality"],
            use_lossless_for_pngs=use_lossless,
            dry_run=False,
            output_format=output_format,
            progress_callback=make_progress_callback(job_id),
            target_size=target_size,
        )

        with jobs_lock:
            jobs[job_id]["log"] += stats.get("log", "") + "\n"

        output_zip_name = f"compressed_{uuid.uuid4().hex}.zip"
        output_zip_path = os.path.join(work_dir, output_zip_name)
        with zipfile.ZipFile(output_zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            for root, _, files in os.walk(output_folder):
                for f in files:
                    file_path = os.path.join(root, f)
                    zipf.write(file_path, arcname=os.path.relpath(file_path, output_folder))

        output_zip_size = os.path.getsize(output_zip_path)
        stats["output_zip_size"] = output_zip_size

        with jobs_lock:
            jobs[job_id]["status"] = "done"
            jobs[job_id]["log"] += (
                f"Compression finished. Output zip: {output_zip_name} "
                f"({round(output_zip_size/1024/1024, 2)} MB)\n"
            )
            jobs[job_id]["output_zip_path"] = output_zip_path
            jobs[job_id]["stats"]           = stats
            jobs[job_id]["finished_at"]     = time.time()

    except Exception as e:
        with jobs_lock:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["log"] += f"Error during processing: {e}\n"


def worker_process_folder(job_id, input_folder, work_dir,
                          output_format="webp", strength="medium",
                          compression_type="lossy", target_size=None):
    with jobs_lock:
        jobs[job_id]["status"] = "running"
        jobs[job_id]["log"] += "Worker started...\n"
    try:
        output_folder = os.path.join(work_dir, "output")
        preset       = STRENGTH_PRESETS.get(strength, STRENGTH_PRESETS["medium"])
        use_lossless = compression_type == "lossless"

        stats = compress_folder(
            input_folder=input_folder,
            output_folder=output_folder,
            default_quality=preset["default_quality"],
            jpg_quality=preset["jpg_quality"],
            png_quality=preset["png_quality"],
            use_lossless_for_pngs=use_lossless,
            dry_run=False,
            output_format=output_format,
            progress_callback=make_progress_callback(job_id),
            target_size=target_size,
        )

        with jobs_lock:
            jobs[job_id]["log"] += stats.get("log", "") + "\n"

        output_zip_name = f"compressed_{uuid.uuid4().hex}.zip"
        output_zip_path = os.path.join(work_dir, output_zip_name)
        with zipfile.ZipFile(output_zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            for root, _, files in os.walk(output_folder):
                for f in files:
                    file_path = os.path.join(root, f)
                    zipf.write(file_path, arcname=os.path.relpath(file_path, output_folder))

        output_zip_size = os.path.getsize(output_zip_path)
        stats["output_zip_size"] = output_zip_size

        with jobs_lock:
            jobs[job_id]["status"] = "done"
            jobs[job_id]["log"] += (
                f"Compression finished. Output zip: {output_zip_name} "
                f"({round(output_zip_size/1024/1024, 2)} MB)\n"
            )
            jobs[job_id]["output_zip_path"] = output_zip_path
            jobs[job_id]["stats"]           = stats
            jobs[job_id]["finished_at"]     = time.time()

    except Exception as e:
        with jobs_lock:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["log"] += f"Error during processing: {e}\n"

# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def index():
    return render_template("compressor.html")

@app.route("/image-compressor", methods=["GET"])
def image_compressor():
    return render_template("compressor.html")

@app.route("/upload_async", methods=["POST"])
def upload_async():
    if "folder_zip" not in request.files:
        return jsonify({"error": "No file part in the request."}), 400

    file = request.files["folder_zip"]
    if file.filename == "":
        return jsonify({"error": "No file selected."}), 400

    filename = secure_filename(file.filename)
    if os.path.splitext(filename)[1].lower() not in UPLOAD_EXTENSIONS:
        return jsonify({"error": "Please upload a .zip file."}), 400

    job_id  = uuid.uuid4().hex
    work_dir = os.path.join(BASE_JOBS_DIR, f"imgcmp_{job_id}")
    os.makedirs(work_dir, exist_ok=True)

    input_zip_path = os.path.join(work_dir, filename)
    file.save(input_zip_path)

    output_format    = request.form.get("output_format", "webp").lower().strip()
    strength         = request.form.get("strength", "medium").lower().strip()
    compression_type = request.form.get("compression_type", "lossy").lower().strip()
    target_size      = parse_target_size(request.form.get("target_resolution", "none"))

    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "status": "pending",
            "work_dir": work_dir,
            "input_zip": input_zip_path,
            "output_zip_path": None,
            "log": (
                f"Job created at {time.ctime()}\n"
                f"Job folder: {work_dir}\n"
                f"Output format: {output_format} | Strength: {strength} | "
                f"Type: {compression_type} | Resolution: {target_size or 'original'}\n"
            ),
            "stats": None,
            "progress": None,
            "created_at": time.time(),
            "finished_at": None,
        }

    threading.Thread(
        target=worker_process,
        args=(job_id, input_zip_path, work_dir, output_format, strength, compression_type, target_size),
        daemon=True,
    ).start()

    return jsonify({"job_id": job_id}), 202


@app.route("/upload_folder_async", methods=["POST"])
def upload_folder_async():
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "No files uploaded."}), 400

    image_files = [
        f for f in files
        if os.path.splitext(f.filename)[1].lower() in IMAGE_EXTENSIONS
    ]
    if not image_files:
        return jsonify({"error": "No supported image files found in the folder."}), 400

    job_id       = uuid.uuid4().hex
    work_dir     = os.path.join(BASE_JOBS_DIR, f"imgcmp_{job_id}")
    input_folder = os.path.join(work_dir, "input")
    os.makedirs(input_folder, exist_ok=True)

    for f in image_files:
        parts     = f.filename.replace("\\", "/").split("/")
        safe_parts = [secure_filename(p) for p in parts if p]
        if not safe_parts:
            continue
        dest_path = os.path.join(input_folder, *safe_parts)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        f.save(dest_path)

    output_format    = request.form.get("output_format", "webp").lower().strip()
    strength         = request.form.get("strength", "medium").lower().strip()
    compression_type = request.form.get("compression_type", "lossy").lower().strip()
    target_size      = parse_target_size(request.form.get("target_resolution", "none"))

    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "status": "pending",
            "work_dir": work_dir,
            "input_zip": None,
            "output_zip_path": None,
            "log": (
                f"Job created at {time.ctime()}\n"
                f"Job folder: {work_dir}\n"
                f"Uploaded {len(image_files)} image(s) from folder.\n"
                f"Output format: {output_format} | Strength: {strength} | "
                f"Type: {compression_type} | Resolution: {target_size or 'original'}\n"
            ),
            "stats": None,
            "progress": None,
            "created_at": time.time(),
            "finished_at": None,
        }

    threading.Thread(
        target=worker_process_folder,
        args=(job_id, input_folder, work_dir, output_format, strength, compression_type, target_size),
        daemon=True,
    ).start()

    return jsonify({"job_id": job_id}), 202


@app.route("/status/<job_id>")
def status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "job not found"}), 404
        resp = {
            "job_id": job_id,
            "status": job["status"],
            "stats_available": bool(job.get("stats")),
            "finished_at": job.get("finished_at"),
            "progress": job.get("progress"),
        }
        if job.get("stats"):
            s = job["stats"]
            resp["stats"] = {
                "total_original_size":  s.get("total_original_size", 0),
                "total_converted_size": s.get("total_converted_size", 0),
                "size_diff":            s.get("size_diff"),
                "reduction_percent":    s.get("reduction_percent"),
                "total_images_parsed":  s.get("total_images_parsed", 0),
                "converted_count":      s.get("converted_count", 0),
                "output_zip_size":      s.get("output_zip_size"),
            }
        return jsonify(resp)


@app.route("/log/<job_id>")
def log(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "job not found"}), 404
        return jsonify({"job_id": job_id, "log": job.get("log", "")})


@app.route("/download/<job_id>")
def download(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            flash("Download file not found or expired.")
            return redirect(url_for("index"))
        if job.get("status") != "done":
            flash("Job not ready yet.")
            return redirect(url_for("index"))
        output_zip_path = job.get("output_zip_path")
        if not output_zip_path or not os.path.exists(output_zip_path):
            flash("Download file not found.")
            return redirect(url_for("index"))
    return send_file(output_zip_path, as_attachment=True, download_name="compressed_images.zip")

# ── Background cleaner ───────────────────────────────────────────────────────

def cleaner_loop():
    while True:
        try:
            now       = time.time()
            to_delete = []
            with jobs_lock:
                for jid, job in list(jobs.items()):
                    finished_at = job.get("finished_at")
                    created_at  = job.get("created_at", 0)
                    work_dir    = job.get("work_dir")
                    if finished_at and (now - finished_at) > RETENTION_SECONDS:
                        to_delete.append((jid, work_dir))
                    elif (now - created_at) > (2 * RETENTION_SECONDS):
                        to_delete.append((jid, work_dir))

            for jid, work_dir in to_delete:
                app.logger.info("Cleaner removing job %s -> %s", jid, work_dir)
                safe_rmtree(work_dir)
                with jobs_lock:
                    jobs.pop(jid, None)

        except Exception as e:
            app.logger.exception("Cleaner loop error: %s", e)

        time.sleep(60 * 60)

threading.Thread(target=cleaner_loop, daemon=True).start()

# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    port = 5000
    if "-p" in sys.argv:
        try:
            port = int(sys.argv[sys.argv.index("-p") + 1])
        except Exception:
            pass
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_ENV") == "development")
