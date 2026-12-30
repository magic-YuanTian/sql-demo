import json
import re
import sqlite3
from sqlite_guard import guard
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import sys

ROOT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT_DIR / "utils"))

from openai_api import chat_completion


SPIDER_DATA_DIR = ROOT_DIR / "data" / "spider"
BIRD_DATA_DIR = ROOT_DIR / "data" / "bird"
MAX_GROUNDING_PROBES = 5  # Default max probe attempts
MAX_REPAIR_ATTEMPTS = 3 # Default max repair attempts


def _strip_code_fences(text: str) -> str:
    t = text.strip()
    m = re.search(r"```(?:sql|json)?\s*(.*?)\s*```", t, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return t


def _is_single_statement(sql: str) -> bool:
    s = sql.strip()
    s = s[:-1] if s.endswith(";") else s
    return ";" not in s and "--" not in s


def _looks_like_select(sql: str) -> bool:
    s = sql.lstrip().lower()
    return s.startswith("select") or s.startswith("with")


def _maybe_limit_one(sql: str) -> str:
    s = sql.strip().rstrip(";")
    if re.search(r"\blimit\b", s, re.IGNORECASE):
        return s
    return f"{s} LIMIT 1"


MAX_KEPT_ROWS = 5000  # rows of one result kept in memory; callers only show the first few


class _Rows(list):
    """The first ``MAX_KEPT_ROWS`` rows of a result; ``len()`` is the full row count.

    Model-written SQL can return millions of rows (a join without a condition on
    a large BIRD database). Callers only slice the first rows and report the
    count, so the rest is counted but not kept.
    """

    total = 0

    def __len__(self):
        return self.total


class DatabaseEnv:
    def __init__(self, db_id: str, dataset: str = "spider"):
        # db_id arrives in the request and is joined into a path below.
        if not re.fullmatch(r"[A-Za-z0-9_\-]+", str(db_id)):
            raise ValueError(f"Unknown database: {db_id}")
        self.db_id = db_id
        self.dataset = dataset
        if dataset == "bird":
            self.db_path = str(BIRD_DATA_DIR / "databases" / db_id / f"{db_id}.sqlite")
        else:
            self.db_path = str(SPIDER_DATA_DIR / "database" / db_id / f"{db_id}.sqlite")
        self._fk_info_cache: Optional[Dict[str, List[Dict[str, str]]]] = None

    def execute(self, sql: str) -> Tuple[List[str], List[tuple], Optional[str]]:
        try:
            conn = guard(sqlite3.connect(self.db_path), read_only=True, seconds=30)  # model-written SQL
            conn.text_factory = lambda b: b.decode(errors="ignore")
            cur = conn.cursor()
            cur.execute(sql)
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = _Rows()
            total = 0
            for row in cur:
                if total < MAX_KEPT_ROWS:
                    rows.append(row)
                total += 1
            rows.total = total
            conn.close()
            return cols, rows, None
        except Exception as e:
            return [], [], str(e)

    def explain_err(self, sql: str) -> Optional[str]:
        try:
            conn = guard(sqlite3.connect(self.db_path), read_only=True, seconds=30)  # model-written SQL
            conn.text_factory = lambda b: b.decode(errors="ignore")
            cur = conn.cursor()
            cur.execute(f"EXPLAIN QUERY PLAN {sql.strip().rstrip(';')}")
            cur.fetchall()
            conn.close()
            return None
        except Exception as e:
            return str(e)

    def schema_overview(self) -> str:
        cols, rows, err = self.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        )
        tables = [r[0] for r in rows] if rows else []
        out: List[str] = []
        for t in tables:
            _, info, _ = self.execute(f"PRAGMA table_info(`{t}`);")
            col_names = [r[1] for r in info] if info else []
            _, fk_rows, _ = self.execute(f"PRAGMA foreign_key_list(`{t}`);")
            fks = [f"{r[3]} -> {r[2]}.{r[4]}" for r in fk_rows] if fk_rows else []
            line = f"Table {t}: {col_names}"
            if fks:
                line += f" | FKs: {fks}"
            out.append(line)
        return "\n".join(out)

    def get_foreign_keys(self) -> Dict[str, List[Dict[str, str]]]:
        """Get foreign key relationships for all tables (cached)."""
        if self._fk_info_cache is None:
            self._fk_info_cache = {}
            cols, rows, _ = self.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
            )
            tables = [r[0] for r in rows] if rows else []
            for t in tables:
                _, fk_rows, _ = self.execute(f"PRAGMA foreign_key_list(`{t}`);")
                fks = []
                for r in fk_rows:
                    fks.append({
                        "from_table": t,
                        "from_column": r[3],
                        "to_table": r[2],
                        "to_column": r[4],
                    })
                if fks:
                    self._fk_info_cache[t] = fks
        return self._fk_info_cache

    def sample_values(self, table: str, column: str, limit: int = 3) -> List[Any]:
        cols, rows, err = self.execute(
            f"SELECT DISTINCT `{column}` FROM `{table}` WHERE `{column}` IS NOT NULL LIMIT {int(limit)}"
        )
        if err or not rows:
            return []
        vals = []
        for r in rows:
            v = r[0]
            if isinstance(v, str) and len(v) > 60:
                v = v[:60] + "..."
            vals.append(v)
        return vals


@dataclass
class Grounding:
    relevant_columns: Dict[str, List[str]]
    value_mappings: Dict[str, str]
    probes: List[Dict[str, str]]


GROUNDING_SYSTEM = """You are grounding a text-to-SQL problem.
You may request probe queries to confirm exact values or column formats.

Return JSON only:
{
  "action": "probe" | "done",
  "probe_sql": "SELECT ... LIMIT 5",
  "relevant_columns": {"table": ["col1","col2"]},
  "value_mappings": {"term": "exact_db_value"}
}
Rules:
- Do NOT write the final SQL here.
- Prefer probes that disambiguate schema formats (time/date/string vs numeric) and exact string constants.
"""


def _ground(question: str, env: DatabaseEnv, evidence: str = "", verbose: bool = False, max_probes: int = MAX_GROUNDING_PROBES) -> Grounding:
    schema = env.schema_overview()
    probes: List[Dict[str, str]] = []
    rel_cols: Dict[str, List[str]] = {}
    val_map: Dict[str, str] = {}

    for _ in range(max_probes):
        prompt = f"""Question: {question}
Evidence: {evidence or "(none)"}

Schema:
{schema}

Prior probes:
{json.dumps(probes, indent=2) if probes else "(none)"}"""
        resp = chat_completion(
            [{"role": "system", "content": GROUNDING_SYSTEM}, {"role": "user", "content": prompt}],
            temperature=0,
        )
        obj = {}
        try:
            obj = json.loads(_strip_code_fences(resp))
        except Exception:
            obj = {}

        for t, cols in (obj.get("relevant_columns") or {}).items():
            rel_cols.setdefault(t, [])
            for c in cols or []:
                if c not in rel_cols[t]:
                    rel_cols[t].append(c)
        val_map.update(obj.get("value_mappings") or {})

        if str(obj.get("action", "done")).lower() != "probe":
            break
        sql = _strip_code_fences(str(obj.get("probe_sql", "")))
        if not sql:
            break
        cols, rows, err = env.execute(sql)
        obs = f"ERROR: {err}" if err else f"Columns: {cols}; Rows: {rows[:5]}"
        probes.append({"sql": sql, "obs": obs})
        if verbose:
            print(sql)
            print(obs)

    return Grounding(relevant_columns=rel_cols, value_mappings=val_map, probes=probes)


def _extract_constraints(question: str, evidence: str) -> Dict[str, Any]:
    """Enhanced constraint extraction with percentage detection."""
    q = question.lower()
    e = (evidence or "").lower()
    text = q + "\n" + e

    # Hard operators
    needs_distinct = bool(re.search(r"\b(distinct|different|unique)\b", text))

    # Top-k / limit
    limit_k: Optional[int] = None
    m = re.search(r"\btop\s+(\d+)\b", text)
    if m:
        limit_k = int(m.group(1))
    elif re.search(r"\b(most|highest|largest|maximum|best|oldest|youngest|lowest|smallest|fastest)\b", text):
        limit_k = 1

    # Ranking requirement
    needs_rank = bool(re.search(r"\brank\b", text))

    # Null-safe ordering (generalized superlatives)
    wants_largest = bool(re.search(r"\b(largest|biggest|highest|maximum|oldest|most|best|fastest|longest|greatest)\b", text))
    wants_smallest = bool(re.search(r"\b(smallest|lowest|minimum|youngest|least|worst|slowest|shortest|fewest)\b", text))

    # Explicit category lists
    explicit_in_values = re.findall(r"\b[A-Z]{2,}\b", question)
    explicit_in_values = [v for v in explicit_in_values if 2 <= len(v) <= 6]

    # Output shape hints
    wants_count = bool(re.search(r"^\s*how many\b|\bnumber of\b", q))
    wants_percentage = bool(re.search(r"\bpercentage\b|\brate\b", text))
    
    # Enhanced: Percentage detection with numerator/denominator hints
    percentage_info: Optional[Dict[str, str]] = None
    if wants_percentage:
        pct_patterns = [
            (r"percentage\s+of\s+(\w+)\s+that\s+(\w+)", "denominator", "numerator"),
            (r"rate\s+of\s+(\w+)\s+per\s+(\w+)", "numerator", "denominator"),
            (r"(\w+)\s+as\s+percentage\s+of\s+(\w+)", "numerator", "denominator"),
            (r"(\w+)\s+percentage\s+of\s+(\w+)", "numerator", "denominator"),
        ]
        for pattern, num_label, den_label in pct_patterns:
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                percentage_info = {num_label: m.group(1), den_label: m.group(2)}
                break

    return {
        "needs_distinct": needs_distinct,
        "limit_k": limit_k,
        "needs_rank": needs_rank,
        "wants_largest": wants_largest,
        "wants_smallest": wants_smallest,
        "explicit_in_values": sorted(set(explicit_in_values)),
        "wants_count": wants_count,
        "wants_percentage": wants_percentage,
        "percentage_info": percentage_info,
        "must_follow_evidence": bool(evidence),
    }


SQL_SYSTEM = """Write ONE SQLite SQL query only. Remeber you are a SQL expert and you are writing the best SQL query.
Strict rules:
- Single statement (no semicolons inside, no comments).
- Return ONLY what is asked (no extra columns).
- Follow Evidence/Hints strictly when provided (they are part of the benchmark).
- For JOINs, prefer using foreign key relationships over name-based joins when available.
- For percentage queries, ensure correct numerator/denominator calculation.
"""


def _generate_sql(
    question: str,
    env: DatabaseEnv,
    grounding: Grounding,
    constraints: Dict[str, Any],
    evidence: str = "",
) -> str:
    samples: Dict[str, Dict[str, List[Any]]] = {}
    for t, cols in (grounding.relevant_columns or {}).items():
        samples[t] = {}
        for c in cols[:8]:
            samples[t][c] = env.sample_values(t, c, limit=3)

    # Conservative improvement: Provide foreign key hints (proven effective)
    fk_info = env.get_foreign_keys()
    fk_hint = ""
    if fk_info:
        fk_hint = "\n\nForeign key relationships (prefer these for JOINs):\n"
        for table, fks in fk_info.items():
            for fk in fks:
                fk_hint += f"  {fk['from_table']}.{fk['from_column']} -> {fk['to_table']}.{fk['to_column']}\n"

    # Enhanced constraint description with percentage hints
    constraint_desc = json.dumps(constraints, indent=2)
    if constraints.get("percentage_info"):
        pct_info = constraints["percentage_info"]
        constraint_desc += f"\n\nPercentage calculation hint: {pct_info}"

    prompt = f"""Question: {question}
Evidence: {evidence or "(none)"}

Constraints (hard):
{constraint_desc}

Value mappings (use exact values):
{json.dumps(grounding.value_mappings, indent=2)}

Relevant columns (suggested):
{json.dumps(grounding.relevant_columns, indent=2)}

Samples (to avoid format errors):
{json.dumps(samples, indent=2)}

Probe observations:
{json.dumps(grounding.probes, indent=2) if grounding.probes else "(none)"}

Schema overview:
{env.schema_overview()}
{fk_hint}

Now write the SQL query. Output ONLY SQL."""

    resp = chat_completion(
        [{"role": "system", "content": SQL_SYSTEM}, {"role": "user", "content": prompt}],
        temperature=0,
    )
    return _strip_code_fences(resp).strip().rstrip(";")


REPAIR_SYSTEM_BASE = "Fix the SQL. Output ONE SQLite SQL statement only (no explanation)."

REPAIR_SYSTEM_SCHEMA = """Fix the SQL schema/table/column errors.
Common issues:
- Wrong table or column names (check spelling and schema)
- Missing JOIN conditions or wrong JOIN keys (prefer foreign keys over name fields)
- Incorrect data types in comparisons
- Wrong table selection
Output ONE SQLite SQL statement only (no explanation)."""

REPAIR_SYSTEM_LOGIC = """Fix the SQL logic errors.
Common issues:
- Incorrect percentage calculation (check numerator/denominator)
- Wrong aggregation function (COUNT vs COUNT(DISTINCT))
- Missing or incorrect JOIN type
- Wrong GROUP BY key (should match aggregation context)
Output ONE SQLite SQL statement only (no explanation)."""


def _detect_percentage_issues(sql: str, constraints: Dict[str, Any]) -> List[str]:
    """Detect percentage calculation issues (conservative, only for percentage questions)."""
    issues = []
    
    if not constraints.get("wants_percentage"):
        return issues
    
    sql_lower = sql.lower()
    
    # Check if percentage calculation exists
    has_percentage = bool(re.search(r"percentage|percent|\s*/\s*\w+|100\s*\*", sql_lower))
    
    if has_percentage and constraints.get("percentage_info"):
        pct_info = constraints["percentage_info"]
        num_term = pct_info.get("numerator", "").lower()
        den_term = pct_info.get("denominator", "").lower()
        
        # Check if both terms appear (conservative check)
        if num_term and num_term not in sql_lower:
            issues.append(f"Percentage numerator term '{num_term}' not found in SQL.")
        if den_term and den_term not in sql_lower:
            issues.append(f"Percentage denominator term '{den_term}' not found in SQL.")
    
    return issues


def _violations(sql: str, constraints: Dict[str, Any]) -> List[str]:
    """Violation detection (same as Agent11, plus percentage check)."""
    s = sql.lower()
    v: List[str] = []
    
    # Basic constraint checks (same as Agent11)
    if constraints.get("needs_distinct") and "distinct" not in s:
        v.append("Missing DISTINCT (question asks distinct/unique/different).")
    if constraints.get("needs_rank") and ("rank(" not in s and "row_number(" not in s and "dense_rank(" not in s):
        v.append("Missing ranking function (question asks rank).")
    if constraints.get("limit_k") is not None and "limit" not in s:
        v.append("Missing LIMIT for top/most/highest/lowest/oldest/fastest style query.")
    if constraints.get("explicit_in_values"):
        cats = constraints["explicit_in_values"]
        if len(cats) >= 2:
            present = sum(1 for c in cats if c.lower() in s)
            if present < min(2, len(cats)):
                v.append(f"Missing explicit category values from question: {cats}")
    if (constraints.get("wants_largest") or constraints.get("wants_smallest")) and "is not null" not in s:
        v.append("Likely missing IS NOT NULL filter for ordering by a nullable column (largest/smallest query).")
    
    # Conservative addition: percentage check (proven useful)
    v.extend(_detect_percentage_issues(sql, constraints))
    
    # Basic structure checks
    if not _is_single_statement(sql):
        v.append("Multiple statements or comments detected; must be a single statement.")
    if not _looks_like_select(sql):
        v.append("Query must be SELECT/CTE.")
    
    return v


def _repair_sql(
    question: str,
    env: DatabaseEnv,
    grounding: Grounding,
    constraints: Dict[str, Any],
    evidence: str,
    bad_sql: str,
    issues: List[str],
    explain_err: Optional[str],
    repair_history: Optional[List[str]] = None,
) -> str:
    """Enhanced repair with error-type-specific strategies."""
    
    # Determine repair strategy based on error type (conservative improvement)
    has_schema_error = explain_err and ("no such" in str(explain_err).lower() or "ambiguous" in str(explain_err).lower())
    has_logic_error = any("percentage" in issue.lower() or "aggregation" in issue.lower() or "group by" in issue.lower() for issue in issues)
    
    if has_schema_error:
        repair_system = REPAIR_SYSTEM_SCHEMA
    elif has_logic_error:
        repair_system = REPAIR_SYSTEM_LOGIC
    else:
        repair_system = REPAIR_SYSTEM_BASE
    
    # Build repair history note
    history_note = ""
    if repair_history:
        history_note = "\n\nPrevious repair attempts (avoid repeating these mistakes):\n"
        for i, prev_sql in enumerate(repair_history[-2:], 1):
            history_note += f"Attempt {i}: {prev_sql[:150]}...\n"
    
    # Get FK info for repair (helpful for schema errors)
    fk_info = env.get_foreign_keys()
    fk_hint = ""
    if fk_info and has_schema_error:
        fk_hint = "\n\nForeign key relationships (use these for JOINs):\n"
        for table, fks in fk_info.items():
            for fk in fks:
                fk_hint += f"  {fk['from_table']}.{fk['from_column']} -> {fk['to_table']}.{fk['to_column']}\n"
    
    prompt = f"""Question: {question}
Evidence: {evidence or "(none)"}

Constraints:
{json.dumps(constraints, indent=2)}

Schema overview:
{env.schema_overview()}
{fk_hint}

Relevant columns:
{json.dumps(grounding.relevant_columns, indent=2)}

Value mappings:
{json.dumps(grounding.value_mappings, indent=2)}

Bad SQL:
{bad_sql}

Problems:
- Issues: {issues}
- EXPLAIN error: {explain_err}
{history_note}

Return a corrected SQL that satisfies ALL constraints."""
    
    resp = chat_completion(
        [{"role": "system", "content": repair_system}, {"role": "user", "content": prompt}],
        temperature=0,
    )
    return _strip_code_fences(resp).strip().rstrip(";")


class PV_SQL:
    def __init__(
        self,
        db_id: str,
        dataset: str = "spider",
        verbose: bool = False,
        evidence: str = "",
        max_probes: int = MAX_GROUNDING_PROBES,
        max_repairs: int = MAX_REPAIR_ATTEMPTS,
    ):
        self.db_id = db_id
        self.dataset = dataset
        self.verbose = verbose
        self.evidence = evidence
        self.max_probes = max_probes
        self.max_repairs = max_repairs
        self.env = DatabaseEnv(db_id, dataset=dataset)

    def run(self, question: str) -> str:
        # Step 1: Grounding (same as Agent11)
        grounding = _ground(
            question,
            self.env,
            evidence=self.evidence,
            verbose=self.verbose,
            max_probes=self.max_probes,
        )
        
        # Step 2: Extract constraints (enhanced with percentage detection)
        constraints = _extract_constraints(question, self.evidence)
        
        # Step 3: Generate initial SQL (with FK hints)
        sql = _generate_sql(question, self.env, grounding, constraints, evidence=self.evidence)

        # Step 4: Repair loop (same as Agent11, but with error-type-specific repair)
        repair_count = 0
        repair_history: List[str] = []
        previous_sql = sql

        while repair_count < self.max_repairs:
            # Check for violations
            issues = _violations(sql, constraints)
            explain_err = self.env.explain_err(sql)
            if explain_err:
                issues.append(f"EXPLAIN failed: {explain_err}")

            # Check execution
            _, _, err = self.env.execute(_maybe_limit_one(sql))
            if err:
                issues.append(f"Execution error: {err}")

            # If no issues, we're done
            if not issues:
                if self.verbose:
                    print(f"[PV_SQL] SQL validated after {repair_count} repair(s)")
                break

            # Early exit: if SQL hasn't changed
            if repair_count > 0 and sql.strip() == previous_sql.strip():
                if self.verbose:
                    print(f"[PV_SQL] SQL unchanged after repair, stopping (attempt {repair_count + 1}/{self.max_repairs})")
                break

            # Perform repair
            previous_sql = sql
            repair_count += 1
            
            if self.verbose:
                print(f"[PV_SQL] Repair attempt {repair_count}/{self.max_repairs}")
                print(f"[PV_SQL] Issues: {issues}")

            sql = _repair_sql(
                question=question,
                env=self.env,
                grounding=grounding,
                constraints=constraints,
                evidence=self.evidence,
                bad_sql=sql,
                issues=issues,
                explain_err=explain_err,
                repair_history=repair_history,
            )
            
            repair_history.append(sql)

        return sql


def generate_sql(
    question: str,
    db_id: str,
    verbose: bool = False,
    dataset: str = "spider",
    evidence: str = "",
    schema: str = None,  # kept for API compatibility
    max_probes: int = MAX_GROUNDING_PROBES,
    max_repairs: int = MAX_REPAIR_ATTEMPTS,
) -> str:
    """
    Generate SQL query with conservative improvements.
    
    Args:
        question: Natural language question
        db_id: Database identifier
        verbose: Print debug information
        dataset: Dataset name ("spider" or "bird")
        evidence: Additional evidence/hints
        schema: Unused, kept for API compatibility
        max_probes: Maximum number of grounding probe queries (default: 7)
        max_repairs: Maximum number of repair attempts (default: 5)
    
    Returns:
        Generated SQL query string
    """
    agent = PV_SQL(
        db_id=db_id,
        dataset=dataset,
        verbose=verbose,
        evidence=evidence,
        max_probes=max_probes,
        max_repairs=max_repairs,
    )
    return agent.run(question)

