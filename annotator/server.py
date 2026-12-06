"""
Wall annotator backend.

Usage:
    python server.py --dir /path/to/images [--port 8000]

Serves a browser-based annotator UI. Point it at a folder of .jpg/.jpeg
floorplan images; each image gets a sibling <same_basename>.json holding
its wall-segment annotation, created/updated as you annotate.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

app = FastAPI()

# Populated at startup from --db (default: $ANNOTATOR_DB, else next to this file)
DB_PATH: Path = Path(os.environ.get("ANNOTATOR_DB", Path(__file__).parent / "annotator.db"))

SESSION_COOKIE = "annotator_session"
SESSION_DAYS = 30
PBKDF2_ITERATIONS = 200_000
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                created_at    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token      TEXT PRIMARY KEY,
                user_id    INTEGER NOT NULL REFERENCES users(id),
                expires_at TEXT NOT NULL
            );
            -- One row per save. edges_added / edges_removed are computed by
            -- diffing the saved graph against what was on disk before.
            CREATE TABLE IF NOT EXISTS annotation_events (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER NOT NULL REFERENCES users(id),
                filename      TEXT NOT NULL,
                saved_at      TEXT NOT NULL,
                edges_added   INTEGER NOT NULL,
                edges_removed INTEGER NOT NULL,
                edges_total   INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_user ON annotation_events(user_id);
            CREATE INDEX IF NOT EXISTS idx_events_file ON annotation_events(filename);
            """
        )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_password(password: str, salt: bytes = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if "$" not in stored:  # disabled account (see add_user.py --delete)
        return False
    salt_hex, digest_hex = stored.split("$")
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt_hex), PBKDF2_ITERATIONS
    )
    return hmac.compare_digest(digest.hex(), digest_hex)


def start_session(response: Response, user_id: int):
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, user_id, expires.isoformat(timespec="seconds")),
        )
    response.set_cookie(
        SESSION_COOKIE, token,
        max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
    )


def current_user(request: Request) -> sqlite3.Row:
    """FastAPI dependency: 401 unless the request carries a valid session."""
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with db() as conn:
            row = conn.execute(
                """SELECT u.id, u.username, s.expires_at FROM sessions s
                   JOIN users u ON u.id = s.user_id WHERE s.token = ?""",
                (token,),
            ).fetchone()
        if row and row["expires_at"] > now_iso():
            return row
    raise HTTPException(status_code=401, detail="Not logged in")


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

# There is deliberately no public sign-up route: accounts are created by the
# admin with add_user.py.

@app.post("/api/login")
def login(payload: dict, response: Response):
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    with db() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE username = ?", (username,)
        ).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        raise HTTPException(401, "Invalid username or password")
    start_session(response, row["id"])
    return {"username": row["username"]}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "ok"}


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"username": user["username"]}


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

@app.get("/api/stats")
def stats(user=Depends(current_user)):
    """Per-user totals plus the most recent save events (the audit trail)."""
    with db() as conn:
        users = conn.execute(
            """SELECT u.username,
                      COUNT(e.id)                       AS saves,
                      COALESCE(SUM(e.edges_added), 0)   AS edges_added,
                      COALESCE(SUM(e.edges_removed), 0) AS edges_removed,
                      COUNT(DISTINCT e.filename)        AS images,
                      MAX(e.saved_at)                   AS last_active
               FROM users u LEFT JOIN annotation_events e ON e.user_id = u.id
               GROUP BY u.id ORDER BY edges_added DESC"""
        ).fetchall()
        recent = conn.execute(
            """SELECT u.username, e.filename, e.saved_at,
                      e.edges_added, e.edges_removed, e.edges_total
               FROM annotation_events e JOIN users u ON u.id = e.user_id
               ORDER BY e.id DESC LIMIT 200"""
        ).fetchall()
    return {"users": [dict(r) for r in users], "recent": [dict(r) for r in recent]}


def edge_keys(graph: dict) -> set:
    """Identify each edge by its endpoint coordinates (order-independent), so
    the diff is stable even if node ids get renumbered."""
    nodes = {n["id"]: (round(n["x"], 1), round(n["y"], 1)) for n in graph.get("nodes", [])}
    keys = set()
    for e in graph.get("edges", []):
        if e["a"] in nodes and e["b"] in nodes:
            keys.add(tuple(sorted((nodes[e["a"]], nodes[e["b"]]))))
    return keys

@app.middleware("http")
async def add_no_cache_header(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

# Populated at startup from --dir
IMAGE_DIR: Path = None

VALID_EXTS = {".jpg", ".jpeg"}


def annotation_path_for(image_filename: str) -> Path:
    """Given 'floorplan_001.jpg', return Path to 'floorplan_001.json' in the same dir."""
    return IMAGE_DIR / (Path(image_filename).stem + ".json")


@app.get("/api/images")
def list_images(user=Depends(current_user)):
    """Return all jpg/jpeg filenames in IMAGE_DIR, sorted, plus whether each
    already has an annotation on disk (so the frontend can show progress)."""
    if not IMAGE_DIR.is_dir():
        raise HTTPException(status_code=500, detail=f"Directory not found: {IMAGE_DIR}")

    files = sorted(
        p.name for p in IMAGE_DIR.iterdir()
        if p.suffix.lower() in VALID_EXTS and p.is_file()
    )
    result = []
    for f in files:
        ann_path = annotation_path_for(f)
        result.append({"filename": f, "annotated": ann_path.exists()})
    return result


@app.get("/api/image/{filename}")
def get_image(filename: str, user=Depends(current_user)):
    path = IMAGE_DIR / filename
    if not path.is_file() or path.suffix.lower() not in VALID_EXTS:
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(path)


@app.get("/api/annotation/{filename}")
def get_annotation(filename: str, user=Depends(current_user)):
    """Return the saved annotation for this image, or an empty graph if none exists yet."""
    ann_path = annotation_path_for(filename)
    if ann_path.exists():
        with open(ann_path, "r") as f:
            return JSONResponse(json.load(f))
    return JSONResponse({"nodes": [], "edges": []})


@app.post("/api/annotation/{filename}")
def save_annotation(filename: str, payload: dict, user=Depends(current_user)):
    """
    Save the annotation for this image.
    Expected payload shape:
        {
          "image_width": int,
          "image_height": int,
          "nodes": [{"id": int, "x": float, "y": float}, ...],
          "edges": [{"a": node_id, "b": node_id}, ...]
        }
    Stored to disk exactly as received (node/edge graph, pixel coords).
    Normalization to [x1,y1,x2,y2] segments happens at training-data-export
    time, not here, so the annotator always keeps the authoritative graph.
    """
    ann_path = annotation_path_for(filename)

    # Diff against what was on disk so we can credit this user with exactly
    # the edges they added/removed in this save.
    old_keys = set()
    if ann_path.exists():
        try:
            with open(ann_path, "r") as f:
                old_keys = edge_keys(json.load(f))
        except (json.JSONDecodeError, KeyError, TypeError):
            pass
    new_keys = edge_keys(payload)

    with open(ann_path, "w") as f:
        json.dump(payload, f, indent=2)

    added, removed = len(new_keys - old_keys), len(old_keys - new_keys)
    if added or removed:
        with db() as conn:
            conn.execute(
                """INSERT INTO annotation_events
                   (user_id, filename, saved_at, edges_added, edges_removed, edges_total)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user["id"], filename, now_iso(), added, removed, len(new_keys)),
            )
    return {"status": "ok", "path": str(ann_path)}


def main():
    global IMAGE_DIR, DB_PATH

    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True, help="Directory of .jpg/.jpeg images to annotate")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=str(DB_PATH), help="Path to the SQLite user/stats database")
    args = parser.parse_args()

    DB_PATH = Path(args.db).resolve()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    init_db()

    IMAGE_DIR = Path(args.dir).resolve()
    if not IMAGE_DIR.is_dir():
        raise SystemExit(f"Not a directory: {IMAGE_DIR}")

    # Serve the frontend (index.html, annotator.js, style.css) from ./static
    static_dir = Path(__file__).parent / "static"
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

    print(f"Serving annotator for images in: {IMAGE_DIR}")
    print(f"Open: http://localhost:{args.port}")
    uvicorn.run(app, host="0.0.0.0", port=args.port)


if __name__ == "__main__":
    main()