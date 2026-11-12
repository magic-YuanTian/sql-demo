"""
Instrumented PV-SQL pipeline for the live demo.

Mirrors baselines/pv_sql.py (grounding -> constraints -> generation ->
verify/repair loop) but is written as a generator that yields structured events
so the frontend can visualize the probing and verification process live.

The verification stage is upgraded relative to the baseline: instead of only
regex checks on the question, the constraint list is built from three sources —
  * question   — rule-based signals in the question text (DISTINCT, top-k, …)
  * probing    — facts established while probing: exact DB values that were
                 grounded, and tables/columns the probes confirmed necessary
  * structural — SQL well-formedness and live-execution checks
Every constraint is mechanically checkable against the candidate SQL and
carries a rationale explaining where it came from.
"""

import difflib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional

# Self-contained bundle: pv_sql.py and openai_api.py live in this directory,
# the databases live in <bundle>/data/bird/databases.
ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

# openai_api.py imports pandas but never uses it; the import is slow and
# noisy under numpy 2.x, so satisfy it with a stub before importing.
import types  # noqa: E402
sys.modules.setdefault("pandas", types.ModuleType("pandas"))

from openai_api import chat_completion, _reset_token_tracker, _get_token_usage  # noqa: E402
from pv_sql import (  # noqa: E402
    DatabaseEnv,
    Grounding,
    _extract_constraints,
    _generate_sql,
    _repair_sql,
    _strip_code_fences,
    _maybe_limit_one,
    _is_single_statement,
    _looks_like_select,
    MAX_GROUNDING_PROBES,
    MAX_REPAIR_ATTEMPTS,
)

DEMO_MODEL = "gpt-5.4-mini"
MAX_RESULT_ROWS = 50


# Same contract as pv_sql.GROUNDING_SYSTEM, extended with fields that expose
# the agent's reasoning so the demo can visualize the probing process.
GROUNDING_SYSTEM_DEMO = """You are grounding a text-to-SQL problem.
You may request probe queries to confirm exact values or column formats.

Return JSON only:
{
  "thinking": "2-4 sentences of reasoning: what is already known, what is uncertain, and why you choose to probe or stop",
  "insight": "if there are prior probe observations, one concise sentence stating what was learned from the most recent probe; otherwise empty string",
  "action": "probe" | "done",
  "probe_purpose": "if probing: one short sentence on what this probe will disambiguate",
  "probe_sql": "SELECT ... LIMIT 5",
  "relevant_columns": {"table": ["col1","col2"]},
  "value_mappings": {"term": "exact_db_value"}
}
Rules:
- Do NOT write the final SQL here.
- Prefer probes that disambiguate schema formats (time/date/string vs numeric) and exact string constants.
"""


def _event(etype: str, **payload) -> Dict[str, Any]:
    return {"type": etype, "ts": time.time(), **payload}


def _rows_payload(cols: List[str], rows: List[tuple], limit: int = 5) -> Dict[str, Any]:
    return {
        "columns": cols,
        "rows": [[_cell(v) for v in r] for r in rows[:limit]],
        "row_count": len(rows),
        "truncated": len(rows) > limit,
    }


def _cell(v: Any) -> Any:
    if isinstance(v, bytes):
        return v.decode(errors="ignore")
    if isinstance(v, str) and len(v) > 200:
        return v[:200] + "…"
    return v


def _ground_streaming(
    question: str,
    env: DatabaseEnv,
    evidence: str,
    max_probes: int,
) -> Generator[Dict[str, Any], None, Grounding]:
    """Streaming re-implementation of pv_sql._ground with reasoning exposed."""
    schema = env.schema_overview()
    probes: List[Dict[str, str]] = []
    insights: List[str] = []
    rel_cols: Dict[str, List[str]] = {}
    val_map: Dict[str, str] = {}

    for i in range(max_probes):
        prompt = f"""Question: {question}
Evidence: {evidence or "(none)"}

Schema:
{schema}

Prior probes:
{json.dumps(probes, indent=2) if probes else "(none)"}"""

        yield _event("probe_round_start", iteration=i + 1, max_probes=max_probes)

        resp = chat_completion(
            [{"role": "system", "content": GROUNDING_SYSTEM_DEMO},
             {"role": "user", "content": prompt}],
            temperature=0,
            model=DEMO_MODEL,
        )
        try:
            obj = json.loads(_strip_code_fences(resp))
        except Exception:
            obj = {}

        # Insight learned from the previous probe's observation
        insight = str(obj.get("insight") or "").strip()
        if insight and probes:
            insights.append(insight)
            yield _event("probe_insight", iteration=i, insight=insight)

        thinking = str(obj.get("thinking") or "").strip()
        action = str(obj.get("action", "done")).lower()
        purpose = str(obj.get("probe_purpose") or "").strip()

        yield _event(
            "probe_thinking",
            iteration=i + 1,
            thinking=thinking or "(no reasoning returned)",
        )

        new_cols: Dict[str, List[str]] = {}
        for t, cols in (obj.get("relevant_columns") or {}).items():
            rel_cols.setdefault(t, [])
            for c in cols or []:
                if c not in rel_cols[t]:
                    rel_cols[t].append(c)
                    new_cols.setdefault(t, []).append(c)
        new_maps = obj.get("value_mappings") or {}
        val_map.update(new_maps)

        yield _event(
            "probe_decision",
            iteration=i + 1,
            action="probe" if action == "probe" else "done",
            purpose=purpose,
            new_relevant_columns=new_cols,
            new_value_mappings=new_maps,
        )

        if action != "probe":
            break

        sql = _strip_code_fences(str(obj.get("probe_sql", "")))
        if not sql:
            yield _event("probe_decision", iteration=i + 1, action="done",
                         purpose="(model chose to probe but returned no SQL)",
                         new_relevant_columns={}, new_value_mappings={})
            break

        yield _event("probe_sql", iteration=i + 1, sql=sql)

        cols, rows, err = env.execute(sql)
        obs = f"ERROR: {err}" if err else f"Columns: {cols}; Rows: {rows[:5]}"
        probes.append({"sql": sql, "obs": obs})

        yield _event(
            "probe_result",
            iteration=i + 1,
            error=err,
            result=None if err else _rows_payload(cols, rows),
        )

    yield _event(
        "grounding_done",
        relevant_columns=rel_cols,
        value_mappings=val_map,
        num_probes=len(probes),
    )
    grounding = Grounding(relevant_columns=rel_cols, value_mappings=val_map, probes=probes)
    grounding.insights = insights  # extra context for constraint building
    return grounding


# ───────────────────────── Constraint building ─────────────────────────
#
# A constraint is a dict:
#   id          unique key
#   kind        how it is checked (keyword / any_keyword / identifier / value /
#               values_majority / single_statement / select_only / explain / execute)
#   name        short title shown in the UI
#   requirement what must hold, in plain language
#   source      "question" | "probing" | "structural"
#   rationale   where this constraint came from (probe insight, question phrase, …)
#   target(s)   what to look for in the SQL

CONSTRAINT_SYSTEM = """You convert grounding evidence into a verification checklist for a text-to-SQL system.
You are given a question, the schema, and what live probing of the database discovered
(relevant columns, exact value mappings, probe queries with observations and insights).

List the schema elements that MUST be used by any correct SQL for this question.
Be conservative: include an item only if the probing evidence or the question makes it
clearly necessary. Do not guess.

Return JSON only:
{
  "required_tables":  [{"table": "frpm", "reason": "one short sentence grounded in the probe evidence"}],
  "required_columns": [{"table": "frpm", "column": "County Name", "reason": "..."}],
  "required_values":  [{"value": "Alameda", "reason": "exact DB string confirmed by probe 1"}]
}
Limits: at most 3 tables, 6 columns, 4 values. Use exact schema spelling."""


def _schema_index(env: DatabaseEnv) -> Dict[str, set]:
    """{table_lower: {column_lower, ...}} for validating LLM-proposed constraints."""
    idx: Dict[str, set] = {}
    _, rows, _ = env.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
    )
    for (t,) in rows or []:
        _, info, _ = env.execute(f"PRAGMA table_info(`{t}`);")
        idx[t.lower()] = {r[1].lower() for r in info or []}
    return idx


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40]


def build_constraints(
    question: str,
    evidence: str,
    env: DatabaseEnv,
    grounding: Grounding,
    rb: Dict[str, Any],
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen_ids = set()

    def add(cid, kind, name, requirement, source, rationale="", target=None, targets=None, meta=None):
        if cid in seen_ids:
            return
        seen_ids.add(cid)
        items.append({
            "id": cid, "kind": kind, "name": name, "requirement": requirement,
            "source": source, "rationale": rationale,
            "target": target, "targets": targets, "meta": meta or {},
        })

    # ── 1. Question-derived (rule-based) ──
    if rb.get("needs_distinct"):
        add("q_distinct", "keyword", "DISTINCT", "SQL must deduplicate with DISTINCT",
            "question", "The question asks for distinct / different / unique values.",
            target="distinct")
    if rb.get("limit_k") is not None:
        k = rb["limit_k"]
        add("q_limit", "keyword", f"Top-{k} LIMIT", f"SQL must select the top {k} row(s) with LIMIT",
            "question", "The question is a superlative / top-N request.", target="limit")
    if rb.get("needs_rank"):
        add("q_rank", "any_keyword", "Ranking function", "SQL must compute an explicit rank",
            "question", "The question asks for a rank.",
            targets=["rank(", "row_number(", "dense_rank("])
    if rb.get("wants_largest") or rb.get("wants_smallest"):
        direction = "largest" if rb.get("wants_largest") else "smallest"
        add("q_nullsafe", "keyword", "NULL-safe ordering",
            "Ordering by a possibly-NULL column must filter with IS NOT NULL",
            "question", f"Superlative ('{direction}') ordering can be corrupted by NULLs.",
            target="is not null")
    if rb.get("wants_count"):
        add("q_count", "keyword", "COUNT aggregate", "The answer must be computed with COUNT(...)",
            "question", "The question asks 'how many' / 'number of'.", target="count(")
    cats = rb.get("explicit_in_values") or []
    if len(cats) >= 2:
        add("q_categories", "values_majority", "Explicit categories",
            f"SQL must reference the category codes mentioned: {', '.join(cats)}",
            "question", "The question enumerates explicit category values.",
            targets=cats)
    if rb.get("wants_percentage"):
        pct = rb.get("percentage_info") or {}
        add("q_percentage", "percentage", "Percentage formula",
            "Both numerator and denominator terms must be reflected in the SQL",
            "question",
            f"Detected percentage with numerator ≈ '{pct.get('numerator', '?')}', "
            f"denominator ≈ '{pct.get('denominator', '?')}'" if pct else
            "The question asks for a percentage / rate.",
            meta={"percentage_info": pct, "wants_percentage": True})

    # ── 2. Probing-derived: grounded exact values (deterministic) ──
    n_vals = 0
    for term, val in (grounding.value_mappings or {}).items():
        if not isinstance(val, str):
            continue
        v = val.strip()
        if len(v) < 2 or n_vals >= 4:
            continue
        cid = f"p_val_{_slug(v)}"
        if cid in seen_ids:
            continue
        add(cid, "value", f"Exact value '{v}'",
            f"SQL must filter with the exact database value '{v}'",
            "probing", f"Probing grounded “{term}” to the exact DB value '{v}'.",
            target=v)
        n_vals += 1

    # ── 3. Probing-derived: required tables/columns (LLM over probe insights) ──
    probe_log = []
    for i, p in enumerate(grounding.probes or [], 1):
        entry = {"probe": i, "sql": p["sql"], "observation": p["obs"][:400]}
        probe_log.append(entry)
    insights = getattr(grounding, "insights", [])

    prompt = f"""Question: {question}
Evidence: {evidence or "(none)"}

Schema:
{env.schema_overview()}

Relevant columns found while probing:
{json.dumps(grounding.relevant_columns, indent=2)}

Value mappings found while probing:
{json.dumps(grounding.value_mappings, indent=2)}

Probe log:
{json.dumps(probe_log, indent=2) if probe_log else "(none)"}

Insights summarized from the probes:
{json.dumps(insights, indent=2) if insights else "(none)"}"""

    try:
        resp = chat_completion(
            [{"role": "system", "content": CONSTRAINT_SYSTEM},
             {"role": "user", "content": prompt}],
            temperature=0,
            model=DEMO_MODEL,
        )
        obj = json.loads(_strip_code_fences(resp))
    except Exception:
        obj = {}

    schema_idx = _schema_index(env)
    for t in (obj.get("required_tables") or [])[:3]:
        name = str(t.get("table", "")).strip()
        if name.lower() not in schema_idx:
            continue  # hallucinated table — drop
        add(f"p_tab_{_slug(name)}", "identifier", f"Table {name}",
            f"SQL must query the table `{name}`",
            "probing", str(t.get("reason", "")).strip(), target=name)
    for c in (obj.get("required_columns") or [])[:6]:
        tab = str(c.get("table", "")).strip().lower()
        col = str(c.get("column", "")).strip()
        if not col or col.lower() not in schema_idx.get(tab, set()):
            continue  # hallucinated column — drop
        add(f"p_col_{_slug(tab)}_{_slug(col)}", "identifier", f"Column {col}",
            f"SQL must use the column `{col}` (table `{c.get('table')}`)",
            "probing", str(c.get("reason", "")).strip(), target=col)
    for v in (obj.get("required_values") or [])[:4]:
        val = str(v.get("value", "")).strip()
        if len(val) < 2:
            continue
        cid = f"p_val_{_slug(val)}"
        add(cid, "value", f"Exact value '{val}'",
            f"SQL must filter with the exact database value '{val}'",
            "probing", str(v.get("reason", "")).strip(), target=val)

    # ── 4. Structural checks (always on) ──
    add("s_single", "single_statement", "Single statement",
        "Exactly one SQL statement, no comments", "structural",
        "Benchmark contract: one SELECT statement.")
    add("s_select", "select_only", "SELECT / CTE only",
        "Query must be a SELECT or WITH expression", "structural",
        "Read-only querying.")
    add("s_explain", "explain", "Schema resolves",
        "SQLite must accept the query plan (tables/columns exist, no ambiguity)",
        "structural", "Checked with EXPLAIN QUERY PLAN on the live database.")
    add("s_exec", "execute", "Executes on live DB",
        "Query must run without error against the database", "structural",
        "Executed with LIMIT 1 as a smoke test.")

    return items


def _word_present(target: str, sql_lower: str) -> bool:
    t = target.lower()
    if re.fullmatch(r"\w+", t):
        return re.search(rf"\b{re.escape(t)}\b", sql_lower) is not None
    return t in sql_lower


def check_constraint(c: Dict[str, Any], sql: str, env: DatabaseEnv) -> Dict[str, Any]:
    """Mechanically evaluate one constraint against the candidate SQL."""
    s = sql.lower()
    kind = c["kind"]
    ok, detail = True, ""

    if kind == "keyword":
        ok = c["target"] in s
        if not ok:
            detail = f"`{c['target'].upper().strip('(')}` not found in SQL."
    elif kind == "any_keyword":
        ok = any(t in s for t in c["targets"])
        if not ok:
            detail = f"None of {', '.join(t.upper().strip('(') for t in c['targets'])} found."
    elif kind == "identifier":
        ok = _word_present(c["target"], s)
        if not ok:
            detail = f"`{c['target']}` is not referenced in the SQL."
    elif kind == "value":
        ok = c["target"].lower() in s
        if not ok:
            detail = f"The exact value '{c['target']}' does not appear in the SQL."
    elif kind == "values_majority":
        targets = c["targets"]
        present = sum(1 for t in targets if t.lower() in s)
        ok = present >= min(2, len(targets))
        detail = "" if ok else f"Only {present}/{len(targets)} category values present: {targets}"
    elif kind == "percentage":
        pct = (c.get("meta") or {}).get("percentage_info") or {}
        issues = []
        num_term = str(pct.get("numerator", "")).lower()
        den_term = str(pct.get("denominator", "")).lower()
        has_pct = bool(re.search(r"percentage|percent|\s*/\s*\w+|100\s*\*", s))
        if has_pct and pct:
            if num_term and num_term not in s:
                issues.append(f"numerator term '{num_term}' missing")
            if den_term and den_term not in s:
                issues.append(f"denominator term '{den_term}' missing")
        ok = not issues
        detail = "; ".join(issues)
    elif kind == "single_statement":
        ok = _is_single_statement(sql)
        detail = "" if ok else "Multiple statements or comments detected."
    elif kind == "select_only":
        ok = _looks_like_select(sql)
        detail = "" if ok else "Query must be SELECT/CTE."
    elif kind == "explain":
        err = env.explain_err(sql)
        ok = err is None
        detail = err or ""
    elif kind == "execute":
        _, _, err = env.execute(_maybe_limit_one(sql))
        ok = err is None
        detail = err or ""

    return {"id": c["id"], "status": "pass" if ok else "fail", "detail": detail}


def run_verification(sql: str, constraints: List[Dict[str, Any]], env: DatabaseEnv) -> List[Dict[str, Any]]:
    return [check_constraint(c, sql, env) for c in constraints]


def _issues_from_checks(checks: List[Dict[str, Any]], constraints: List[Dict[str, Any]]) -> List[str]:
    by_id = {c["id"]: c for c in constraints}
    issues = []
    for r in checks:
        if r["status"] != "fail":
            continue
        c = by_id[r["id"]]
        msg = f"{c['name']}: {r['detail'] or c['requirement']}"
        if c["source"] == "probing" and c["rationale"]:
            msg += f" ({c['rationale']})"
        issues.append(msg)
    return issues


def _repair_strategy(issues: List[str], explain_err: Optional[str]) -> str:
    """Same routing logic as pv_sql._repair_sql."""
    has_schema_error = bool(explain_err) and (
        "no such" in str(explain_err).lower() or "ambiguous" in str(explain_err).lower()
    )
    has_logic_error = any(
        "percentage" in i.lower() or "aggregation" in i.lower() or "group by" in i.lower()
        for i in issues
    )
    if has_schema_error:
        return "schema"
    if has_logic_error:
        return "logic"
    return "base"


REPAIR_REASON_SYSTEM = """You are repairing a SQL query that failed automated verification.
Read the failed checks and the current SQL, then explain how you will fix it.

Rules:
- 1-2 short sentences, plain English, no markdown, no SQL
- Start from what you observed: name the specific failed check(s)
- State the concrete change you will make (e.g. add IS NOT NULL, rewrite the JOIN, add LIMIT 1)
- Be specific — never say only "fix the constraints" or "update the query"
"""


def _fallback_reason_from_issues(issues: List[str]) -> str:
    if not issues:
        return "Verification failed."
    first = issues[0]
    name, _, detail = first.partition(":")
    detail = (detail or first).strip()
    if len(detail) > 120:
        detail = detail[:117] + "..."
    return f"{name.strip()} failed ({detail})."


def _plan_repair(
    question: str,
    bad_sql: str,
    issues: List[str],
    checks: List[Dict[str, Any]],
    constraints: List[Dict[str, Any]],
) -> str:
    by_id = {c["id"]: c for c in constraints}
    failed = []
    for r in checks:
        if r["status"] != "fail":
            continue
        c = by_id[r["id"]]
        failed.append({
            "name": c["name"],
            "requirement": c["requirement"],
            "detail": r.get("detail") or "",
            "rationale": c.get("rationale") or "",
        })

    prompt = f"""Question: {question}

Current SQL:
{bad_sql}

Failed checks:
{json.dumps(failed, indent=2)}

Issue summary:
{json.dumps(issues, indent=2)}"""

    try:
        reason = chat_completion(
            [{"role": "system", "content": REPAIR_REASON_SYSTEM},
             {"role": "user", "content": prompt}],
            temperature=0,
            model=DEMO_MODEL,
        ).strip()
        if reason:
            return reason
    except Exception:
        pass
    return _fallback_reason_from_issues(issues)


def _public_constraint(c: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": c["id"], "name": c["name"], "requirement": c["requirement"],
        "source": c["source"], "rationale": c["rationale"],
    }


# ───────────────────────── Conversation support ─────────────────────────

ROUTER_SYSTEM = """You are the front door of PV-SQL, a data agent connected to a live SQL database.
Decide how to handle each user message.

Intents:
- "query":   the message asks for data that requires querying the database
             (lookups, counts, rankings, aggregations, comparisons, filters).
- "schema":  the message asks about the database itself (which tables/columns exist,
             what the data is about). Answer it directly from the schema provided.
- "chat":    greetings, small talk, thanks, questions about you or how you work,
             or anything unrelated to the data.
- "clarify": ONLY when the message is a data request so vague that no reasonable
             query can be formed at all. If the request is mostly clear, prefer
             "query" with a sensible interpretation instead of asking back.

Return JSON only:
{
  "intent": "query" | "schema" | "chat" | "clarify",
  "reply": "for schema/chat/clarify: the reply to show the user; empty string for query",
  "standalone_question": "for query: the question made fully self-contained, resolving references like 'that county' or 'what about X' from the conversation. If the message is already self-contained, copy it EXACTLY as written — never paraphrase or reword. Empty for other intents.",
  "reason": "one short sentence explaining the routing decision"
}

Reply style: friendly, concise, professional, plain prose (no markdown). When chatting,
you may mention what the connected database is about and invite a data question.
A clarify reply must be a single short question — never a list of options.
Never invent data values — facts about row contents require a query."""


def _route(message: str, history: List[Dict[str, str]], env: DatabaseEnv, db_id: str) -> Dict[str, str]:
    turns = [
        {"question": h.get("question", ""), "answer": h.get("summary", "")}
        for h in history[-5:]
    ]
    prompt = f"""Connected database: {db_id}
Schema:
{env.schema_overview()}

Conversation so far:
{json.dumps(turns, indent=2) if turns else "(none)"}

New user message: {message}"""
    fallback = {"intent": "query", "reply": "", "standalone": message, "reason": ""}
    try:
        resp = chat_completion(
            [{"role": "system", "content": ROUTER_SYSTEM},
             {"role": "user", "content": prompt}],
            temperature=0,
            model=DEMO_MODEL,
        )
        obj = json.loads(_strip_code_fences(resp))
        intent = str(obj.get("intent", "query")).lower()
        if intent not in ("query", "schema", "chat", "clarify"):
            intent = "query"
        standalone = str(obj.get("standalone_question") or "").strip()
        return {
            "intent": intent,
            "reply": str(obj.get("reply") or "").strip(),
            "standalone": standalone or message,
            "reason": str(obj.get("reason") or "").strip(),
        }
    except Exception:
        return fallback


SUMMARY_SYSTEM = """You are the voice of PV-SQL, a text-to-SQL assistant. Given the user's question,
the validated SQL, and its execution result, answer the question in natural language.
- 1-3 sentences, direct and specific; state the key values/numbers from the result.
- If the result has many rows, summarize the pattern and mention a few examples.
- If the result is empty or errored, say so plainly and suggest what may be wrong.
- Plain prose only: no markdown, no SQL jargon."""


def _needs_context_resolution(question: str) -> bool:
    """True when the message likely refers to earlier conversation turns."""
    q = question.strip()
    if not q:
        return False
    if re.search(
        r"(?i)\b("
        r"that|those|these|this|it|its|they|them|their|same|"
        r"previous|prior|above|earlier|last|"
        r"what about|how about|instead"
        r")\b",
        q,
    ):
        return True
    # Very short follow-ups that omit the subject ("And 2020?", "For Minnesota?")
    if len(q.split()) <= 4 and re.match(r"(?i)^(and|for|in|on|with)\b", q):
        return True
    return False


def _meaningfully_different(original: str, rewritten: str) -> bool:
    """True when a rewrite adds/changes content rather than just rephrasing."""
    norm = lambda s: " ".join(re.sub(r"[^a-z0-9 ]+", " ", s.lower()).split())
    a, b = norm(original), norm(rewritten)
    for filler in ("in the database", "from the database", "in this database"):
        b = b.replace(filler, "").strip()
    if a == b:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() < 0.85


def _summarize_answer(
    question: str,
    sql: str,
    result: Optional[Dict[str, Any]],
    error: Optional[str],
    history: List[Dict[str, str]],
) -> str:
    if error:
        outcome = f"Execution error: {error}"
    elif result and result.get("rows"):
        shown = {"columns": result["columns"], "rows": result["rows"][:20],
                 "total_rows": result["row_count"]}
        outcome = json.dumps(shown, default=str)
    else:
        outcome = "The query returned no rows."
    turns = [{"question": h.get("question", ""), "answer": h.get("summary", "")}
             for h in history[-3:]]
    prompt = f"""Earlier conversation (for tone/context only):
{json.dumps(turns, indent=2) if turns else "(none)"}

User question: {question}

Validated SQL:
{sql}

Execution result:
{outcome}"""
    try:
        return chat_completion(
            [{"role": "system", "content": SUMMARY_SYSTEM},
             {"role": "user", "content": prompt}],
            temperature=0,
            model=DEMO_MODEL,
        ).strip()
    except Exception:
        return ""


# ───────────────────────── Full pipeline ─────────────────────────

def run_pipeline(
    question: str,
    db_id: str,
    evidence: str = "",
    dataset: str = "bird",
    history: Optional[List[Dict[str, str]]] = None,
    skip_confirm: bool = False,
    max_probes: int = MAX_GROUNDING_PROBES,
    max_repairs: int = MAX_REPAIR_ATTEMPTS,
) -> Generator[Dict[str, Any], None, None]:
    _reset_token_tracker()
    t0 = time.time()
    env = DatabaseEnv(db_id, dataset=dataset)
    history = history or []

    yield _event("start", question=question, db_id=db_id, evidence=evidence,
                 model=DEMO_MODEL, max_probes=max_probes, max_repairs=max_repairs)

    # --- Phase 0: route the message (data query vs. direct reply) ---
    yield _event("phase", phase="routing", label="Understanding the message")
    route = _route(question, history, env, db_id)
    yield _event("route", intent=route["intent"], reason=route["reason"])

    if route["intent"] != "query":
        default_replies = {
            "chat": f"Hi! I'm PV-SQL, a data agent connected to the {db_id} database. "
                    "Ask me anything about the data and I'll probe the database, verify my SQL, and answer.",
            "schema": "I can tell you about the connected database — ask about its tables or columns.",
            "clarify": "Could you say a bit more about what data you're looking for?",
        }
        yield _event("reply", intent=route["intent"],
                     text=route["reply"] or default_replies.get(route["intent"], default_replies["chat"]))
        return

    # Only ask for confirmation when the message actually depends on prior
    # conversation context and the rewrite materially expands it.
    if (
        history
        and _needs_context_resolution(question)
        and _meaningfully_different(question, route["standalone"])
    ):
        if not skip_confirm:
            # The question was expanded from conversation context — ask the user
            # to confirm the interpretation instead of silently running it.
            yield _event("confirm_rewrite", original=question,
                         standalone=route["standalone"])
            return
        yield _event("contextualized", original=question,
                     standalone=route["standalone"], changed=True)
        question = route["standalone"]

    # --- Phase 1: Probing / grounding ---
    yield _event("phase", phase="probing", label="Probing the database")
    gen = _ground_streaming(question, env, evidence, max_probes)
    grounding: Optional[Grounding] = None
    while True:
        try:
            yield next(gen)
        except StopIteration as stop:
            grounding = stop.value
            break

    # --- Phase 2: Build the verification constraint list ---
    yield _event("phase", phase="constraints", label="Building verification constraints")
    rb = _extract_constraints(question, evidence)
    constraints = build_constraints(question, evidence, env, grounding, rb)
    yield _event("constraints", checklist=[_public_constraint(c) for c in constraints])

    # --- Phase 3: SQL generation ---
    yield _event("phase", phase="generation", label="Generating SQL")
    sql = _generate_sql(question, env, grounding, rb, evidence=evidence)
    yield _event("sql_generated", sql=sql, attempt=0)

    # --- Phase 4: Verification / repair loop (mirrors PV_SQL.run) ---
    yield _event("phase", phase="verification", label="Verifying constraints")
    repair_count = 0
    repair_history: List[str] = []
    previous_sql = sql

    while repair_count < max_repairs:
        checks = run_verification(sql, constraints, env)
        issues = _issues_from_checks(checks, constraints)
        passed = not issues
        yield _event("verification", round=repair_count + 1, sql=sql,
                     checks=checks, passed=passed)

        if passed:
            break

        if repair_count > 0 and sql.strip() == previous_sql.strip():
            yield _event("repair_converged", attempt=repair_count,
                         message="SQL unchanged after repair — stopping early.")
            break

        previous_sql = sql
        repair_count += 1
        explain_err = env.explain_err(sql)
        yield _event("repair_start", attempt=repair_count, max_repairs=max_repairs)

        explanation = _plan_repair(question, previous_sql, issues, checks, constraints)
        yield _event("repair_explanation", attempt=repair_count, explanation=explanation)

        sql = _repair_sql(
            question=question, env=env, grounding=grounding,
            constraints=rb, evidence=evidence,
            bad_sql=previous_sql, issues=issues, explain_err=explain_err,
            repair_history=repair_history,
        )
        repair_history.append(sql)
        yield _event(
            "sql_generated",
            sql=sql,
            attempt=repair_count,
            previous_sql=previous_sql,
            repair_explanation=explanation,
        )

    # --- Phase 5: Final execution + natural-language answer ---
    yield _event("phase", phase="final", label="Summarizing the answer")
    cols, rows, err = env.execute(sql)
    result_payload = None if err else _rows_payload(cols, rows, limit=MAX_RESULT_ROWS)

    summary = _summarize_answer(question, sql, result_payload, err, history)
    if summary:
        yield _event("summary", text=summary)

    yield _event(
        "final",
        sql=sql,
        error=err,
        result=result_payload,
        repairs_used=repair_count,
        probes_used=len(grounding.probes) if grounding else 0,
        elapsed_sec=round(time.time() - t0, 2),
        token_usage=_get_token_usage(),
    )
