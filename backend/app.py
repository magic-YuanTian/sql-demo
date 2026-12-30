"""
PV-SQL Live Demo — Flask backend.

Endpoints:
  GET  /api/databases                          list BIRD databases
  GET  /api/databases/<db>/schema              tables, columns, FKs, row counts
  GET  /api/databases/<db>/tables/<t>          paginated table rows
  GET  /api/databases/<db>/examples            sample questions from BIRD dev.json
  POST /api/databases/<db>/sql                 run a read-only SQL (manual console)
  GET  /api/query/stream                       SSE stream of the PV-SQL pipeline
"""

import json
import os
import sqlite3
from sqlite_guard import guard
from functools import lru_cache
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file
from flask_cors import CORS

from pipeline import run_pipeline

ROOT_DIR = Path(__file__).resolve().parents[1]
BIRD_DB_DIR = ROOT_DIR / "data" / "bird" / "databases"
BIRD_DEV_JSON = ROOT_DIR / "data" / "bird" / "dev.json"
FRONTEND_DIST = ROOT_DIR / "frontend" / "dist"

app = Flask(__name__)
CORS(app)

# Limits for a public, login-free demo; far above what the shipped UI sends.
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024   # request body
MAX_QUESTION_CHARS = 4000
MAX_EVIDENCE_CHARS = 8000
MAX_SQL_CHARS = 20000
MAX_HISTORY_TURNS = 20           # the pipeline reads the last 5
MAX_HISTORY_CHARS = 8000         # per turn


def _db_path(db_id: str) -> Path:
    p = (BIRD_DB_DIR / db_id / f"{db_id}.sqlite").resolve()
    if not p.is_relative_to(BIRD_DB_DIR.resolve()) or not p.exists():
        raise FileNotFoundError(f"Unknown database: {db_id}")
    return p


def _connect_ro(db_id: str) -> sqlite3.Connection:
    conn = guard(sqlite3.connect(f"file:{_db_path(db_id)}?mode=ro", uri=True), read_only=True, seconds=20)
    conn.text_factory = lambda b: b.decode(errors="ignore")
    return conn


def _clean(v):
    if isinstance(v, bytes):
        return v.decode(errors="ignore")
    if isinstance(v, str) and len(v) > 300:
        return v[:300] + "…"
    return v


@app.get("/api/databases")
def list_databases():
    dbs = []
    for d in sorted(BIRD_DB_DIR.iterdir()):
        if not (d / f"{d.name}.sqlite").exists():
            continue
        try:
            conn = _connect_ro(d.name)
            n = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
            conn.close()
        except Exception:
            n = 0
        size_mb = round((d / f"{d.name}.sqlite").stat().st_size / 1e6, 1)
        dbs.append({"db_id": d.name, "num_tables": n, "size_mb": size_mb})
    return jsonify(dbs)


@app.get("/api/databases/<db_id>/schema")
def db_schema(db_id):
    conn = _connect_ro(db_id)
    tables = [
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    out = []
    for t in tables:
        cols = [
            {"name": r[1], "type": r[2], "pk": bool(r[5])}
            for r in conn.execute(f'PRAGMA table_info("{t}")')
        ]
        fks = [
            {"from": r[3], "to_table": r[2], "to_column": r[4]}
            for r in conn.execute(f'PRAGMA foreign_key_list("{t}")')
        ]
        try:
            count = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except Exception:
            count = None
        out.append({"name": t, "columns": cols, "foreign_keys": fks, "row_count": count})
    conn.close()
    return jsonify({"db_id": db_id, "tables": out})


@app.get("/api/databases/<db_id>/tables/<table>")
def table_rows(db_id, table):
    page = max(int(request.args.get("page", 1)), 1)
    page_size = min(max(int(request.args.get("page_size", 25)), 1), 200)
    conn = _connect_ro(db_id)
    valid = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if table not in valid:
        conn.close()
        return jsonify({"error": f"Unknown table: {table}"}), 404
    total = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    cur = conn.execute(
        f'SELECT * FROM "{table}" LIMIT ? OFFSET ?', (page_size, (page - 1) * page_size)
    )
    columns = [d[0] for d in cur.description]
    rows = [[_clean(v) for v in r] for r in cur.fetchall()]
    conn.close()
    return jsonify({
        "table": table, "columns": columns, "rows": rows,
        "page": page, "page_size": page_size, "total": total,
    })


@app.post("/api/databases/<db_id>/sql")
def run_sql(db_id):
    sql = str((request.get_json(silent=True) or {}).get("sql", "")).strip()
    if len(sql) > MAX_SQL_CHARS:
        return jsonify({"error": "The query is too long."}), 400
    low = sql.lstrip().lower()
    if not (low.startswith("select") or low.startswith("with")):
        return jsonify({"error": "Only SELECT / WITH queries are allowed."}), 400
    try:
        conn = _connect_ro(db_id)
        cur = conn.execute(sql)
        columns = [d[0] for d in cur.description] if cur.description else []
        rows = [[_clean(v) for v in r] for r in cur.fetchmany(200)]
        conn.close()
        return jsonify({"columns": columns, "rows": rows, "row_count": len(rows)})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@lru_cache(maxsize=1)
def _dev_examples():
    try:
        return json.loads(BIRD_DEV_JSON.read_text())
    except Exception:
        return []


@app.get("/api/databases/<db_id>/examples")
def examples(db_id):
    ex = [e for e in _dev_examples() if e.get("db_id") == db_id]
    # A spread of difficulties, a handful of each
    picked, seen = [], set()
    for diff in ("simple", "moderate", "challenging"):
        for e in ex:
            if e.get("difficulty") == diff and len([p for p in picked if p["difficulty"] == diff]) < 4:
                if e["question_id"] not in seen:
                    picked.append({
                        "question_id": e["question_id"],
                        "question": e["question"],
                        "evidence": e.get("evidence", ""),
                        "difficulty": diff,
                    })
                    seen.add(e["question_id"])
    return jsonify(picked)


@app.post("/api/query/stream")
def query_stream():
    data = request.get_json(silent=True) or {}
    question = str(data.get("question", "")).strip()
    db_id = str(data.get("db_id", "")).strip()
    evidence = str(data.get("evidence", "")).strip()
    history = data.get("history") or []
    if not isinstance(history, list):
        history = []
    skip_confirm = bool(data.get("skip_confirm"))
    if not question or not db_id:
        return jsonify({"error": "question and db_id are required"}), 400
    try:
        _db_path(db_id)  # db_id becomes part of a file path in the pipeline
    except (FileNotFoundError, OSError, ValueError):
        return jsonify({"error": f"Unknown database: {db_id[:80]}"}), 404
    if len(question) > MAX_QUESTION_CHARS or len(evidence) > MAX_EVIDENCE_CHARS:
        return jsonify({"error": "The question is too long."}), 400
    # Everything here is pasted into model prompts: keep recent, well-formed turns only.
    history = [
        {k: (v[:MAX_HISTORY_CHARS] if isinstance(v, str) else v) for k, v in h.items()}
        for h in history[-MAX_HISTORY_TURNS:] if isinstance(h, dict)
    ]

    def generate():
        try:
            for event in run_pipeline(question, db_id, evidence=evidence,
                                      dataset="bird", history=history,
                                      skip_confirm=skip_confirm):
                yield f"data: {json.dumps(event, default=str)}\n\n"
        except Exception as e:
            # Details (model endpoint, paths) stay in the server log.
            print(f"[query_stream] pipeline failed: {type(e).__name__}: {e}", flush=True)
            yield f"data: {json.dumps({'type': 'error', 'message': 'The pipeline failed on the server. Please try again.'})}\n\n"
        yield "data: {\"type\": \"stream_end\"}\n\n"

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# Serve the prebuilt frontend (frontend/dist) so the demo runs with Python only.
@app.get("/")
@app.get("/<path:path>")
def serve_frontend(path="index.html"):
    if path.startswith("api/"):
        return jsonify({"error": "not found"}), 404
    f = (FRONTEND_DIST / path).resolve()
    if not f.is_relative_to(FRONTEND_DIST.resolve()) or not f.is_file():
        f = FRONTEND_DIST / "index.html"
    if not f.is_file():
        return jsonify({"error": "frontend not built — run `npm run build` in frontend/"}), 404
    return send_file(f)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
