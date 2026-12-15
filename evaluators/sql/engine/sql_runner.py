"""
sql_runner.py - Main CLI & stdio entry point for the Python SQL Execution Engine.
Orchestrates:
  1. Reading JSON contract over stdin
  2. AST Guard syntax & policy validation (ast_guard.py)
  3. Ephemeral schema sandboxed PostgreSQL execution (db_executor.py)
  4. Multiset result comparison & N+1 overflow detection (comparator.py)
  5. Deterministic scoring with partial credit & rubric breakdown
  6. Outputting unified JSON response over stdout
"""

import re
import sys
import json
import logging
from typing import Dict, Any, List, Tuple, Optional

from ast_guard import validate_sql_ast
from capability_registry import build_evaluation_plan
from comparator import compare_query_results
from db_executor import SandboxedSqlRunner, ExecutionWatchdog, ConfigurationError, SecurityPolicyError
from routine_runner import evaluate_routine_test_case
from trigger_runner import evaluate_trigger_test_case
from concurrency_runner import evaluate_transaction_test_case, evaluate_dcl_test_case
from schema_differ import (
    extract_expected_tables,
    normalize_student_ddl,
    compute_name_similarity,
    sanitize_and_split_student_sql,
    prune_bulk_inserts_for_llm,
    rewrite_query_with_schema_mapping,
    infer_column_mapping
)

try:
    import sqlglot
    from sqlglot import exp
    HAS_SQLGLOT = True
except ImportError:
    HAS_SQLGLOT = False

# Configure logging to stderr so stdout remains clean JSON
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format='[%(levelname)s] %(message)s')
logger = logging.getLogger("sql_runner")


def check_ast_concept_match(cand_sql: str, ref_query: str) -> Tuple[bool, float, str]:
    """
    Compares candidate query against reference query requirements using AST / pattern analysis.
    Verifies core educational intent:
      1. ORDER BY clause existence & sort direction (DESC / ASC)
      2. LIMIT value matching
      3. OFFSET value matching
      4. GROUP BY / HAVING presence
      5. JOIN presence
    Returns:
      (matched: bool, score_factor: float, explanation: str)
    """
    if not ref_query or not ref_query.strip():
        return False, 0.0, ""

    cand_upper = re.sub(r'\b(LEFT|RIGHT|FULL)\s+OUTER\s+JOIN\b', r'\1 JOIN', cand_sql.upper())
    ref_upper = re.sub(r'\b(LEFT|RIGHT|FULL)\s+OUTER\s+JOIN\b', r'\1 JOIN', ref_query.upper())

    # 1. ORDER BY & Direction Check
    if 'ORDER BY' in ref_upper:
        if 'ORDER BY' not in cand_upper:
            return False, 0.0, "Missing required ORDER BY clause."
        if 'DESC' in ref_upper and 'DESC' not in cand_upper:
            return False, 0.0, "ORDER BY direction should be DESC."
        if 'ASC' in ref_upper and 'DESC' in cand_upper and 'ASC' not in ref_upper:
            return False, 0.0, "ORDER BY direction should be ASC."

    # 1b. JOIN Direction Check
    outer_joins = ('LEFT JOIN', 'RIGHT JOIN', 'FULL JOIN', 'CROSS JOIN')
    for jtype in outer_joins:
        if jtype in ref_upper and jtype not in cand_upper:
            return False, 0.0, f"Expected {jtype}, but student query did not use {jtype}."
    ref_is_inner = (
        re.search(r'\bINNER\s+JOIN\b', ref_upper)
        or (re.search(r'\bJOIN\b', ref_upper) and not any(j in ref_upper for j in outer_joins))
    )
    if ref_is_inner and any(j in cand_upper for j in ('LEFT JOIN', 'RIGHT JOIN', 'FULL JOIN')):
        return False, 0.0, "Expected INNER JOIN, but student query used an OUTER JOIN."

    # 2. LIMIT Check
    ref_lim_m = re.search(r'\bLIMIT\s+(\d+)\b', ref_upper)
    if ref_lim_m:
        cand_lim_m = re.search(r'\bLIMIT\s+(\d+)\b', cand_upper)
        if not cand_lim_m:
            return False, 0.0, "Missing required LIMIT clause."
        if ref_lim_m.group(1) != cand_lim_m.group(1):
            return False, 0.0, f"Expected LIMIT {ref_lim_m.group(1)}, but got LIMIT {cand_lim_m.group(1)}."

    # 3. OFFSET Check
    ref_off_m = re.search(r'\bOFFSET\s+(\d+)\b', ref_upper)
    if ref_off_m:
        cand_off_m = re.search(r'\bOFFSET\s+(\d+)\b', cand_upper)
        if not cand_off_m:
            return False, 0.0, "Missing required OFFSET clause."
        if ref_off_m.group(1) != cand_off_m.group(1):
            return False, 0.0, f"Expected OFFSET {ref_off_m.group(1)}, but got OFFSET {cand_off_m.group(1)}."

    reasons = []
    if 'ORDER BY' in ref_upper:
        reasons.append("ORDER BY DESC" if 'DESC' in ref_upper else "ORDER BY")
    if ref_lim_m:
        reasons.append(f"LIMIT {ref_lim_m.group(1)}")
    if ref_off_m:
        reasons.append(f"OFFSET {ref_off_m.group(1)}")
    if 'GROUP BY' in ref_upper:
        reasons.append("GROUP BY")
    if 'JOIN' in ref_upper:
        reasons.append("JOIN")

    desc = ", ".join(reasons) if reasons else "required SQL clauses"
    return True, 1.0, f"Query logic correctly demonstrates {desc} on student dataset."


def try_auto_repair_query(
    runner: SandboxedSqlRunner,
    cand_sql: str,
    err_msg: str,
    expected_cols: List[str],
    max_rows: int
) -> Tuple[Optional[List[Tuple]], Optional[List[str]], bool, float, str]:
    """
    Attempts to repair runtime query errors (e.g. column or table naming differences).
    Returns (rows, cols, has_overflow, time_ms, notice_string)
    """
    # 1. Missing Column
    col_match = re.search(r'column\s+"([^"]+)"\s+does not exist', err_msg, re.I)
    if col_match and expected_cols:
        missing_col = col_match.group(1)
        # Find which expected column is NOT in cand_sql
        target_col = None
        for ec in expected_cols:
            if not re.search(rf'\b{re.escape(ec)}\b', cand_sql, re.I):
                target_col = ec
                break

        if not target_col and expected_cols:
            target_col = expected_cols[-1]

        if target_col:
            repaired_sql = re.sub(rf'\b{re.escape(missing_col)}\b', target_col, cand_sql, flags=re.I)
            try:
                r_rows, r_cols, r_overflow, r_time = runner.execute_query(
                    sql_query=repaired_sql,
                    max_rows=max_rows,
                    is_student=True
                )
                notice = f" (Note: Column '{missing_col}' automatically mapped to '{target_col}')"
                return r_rows, r_cols, r_overflow, r_time, notice
            except Exception as rep_err:
                logger.warning(f"Auto-repaired column query failed: {rep_err}")

    # 2. Missing Relation / Table
    tbl_match = re.search(r'relation\s+"([^"]+)"\s+does not exist', err_msg, re.I)
    if tbl_match:
        missing_tbl = tbl_match.group(1)
        try:
            cat_rows, _, _, _ = runner.execute_query(
                sql_query="SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema();",
                max_rows=50,
                is_student=False
            )
            existing_tables = [r[0] for r in cat_rows]
            for ex_tbl in existing_tables:
                if compute_name_similarity(missing_tbl, ex_tbl) >= 0.75:
                    repaired_sql = re.sub(rf'\b{re.escape(missing_tbl)}\b', ex_tbl, cand_sql, flags=re.I)
                    r_rows, r_cols, r_overflow, r_time = runner.execute_query(
                        sql_query=repaired_sql,
                        max_rows=max_rows,
                        is_student=True
                    )
                    notice = f" (Note: Table '{missing_tbl}' automatically mapped to '{ex_tbl}')"
                    return r_rows, r_cols, r_overflow, r_time, notice
        except Exception as tbl_err:
            logger.warning(f"Auto-repaired table query failed: {tbl_err}")

    return None, None, False, 0.0, ""


def _strip_leading_comments(s: str) -> str:
    """Strips leading SQL line/block comments to detect statement keyword without losing @question tags."""
    return re.sub(r'^(?:\s*(?:--[^\r\n]*\r?\n?|/\*[\s\S]*?\*/))+', '', s or '').lstrip()


def _scope_catalog_query(q: str) -> str:
    """Ensures information_schema / pg_indexes queries stay isolated to current_schema()."""
    if not q:
        return q
    ql = q.lower()
    if 'pg_indexes' in ql:
        q = re.sub(r"\bschemaname\s*=\s*'public'", "schemaname = current_schema()", q, flags=re.I)
        if not re.search(r'\b(?:schemaname|current_schema)\b', q, re.I):
            if re.search(r'\bWHERE\b', q, re.I):
                return re.sub(r'\bWHERE\b', 'WHERE schemaname = current_schema() AND', q, count=1, flags=re.I)
            m = re.search(r'\b(ORDER\s+BY|GROUP\s+BY|LIMIT)\b|;', q, re.I)
            return (q[:m.start()] + ' WHERE schemaname = current_schema() ' + q[m.start():]) if m else (q + ' WHERE schemaname = current_schema()')
        return q
    if 'information_schema.' not in ql:
        return q
    q = re.sub(r"\b(table_schema|constraint_schema)\s*=\s*'public'", r"\1 = current_schema()", q, flags=re.I)
    if re.search(r'\b(?:table_schema|constraint_schema|current_schema)\b', q, re.I):
        return q
    if re.search(r'\bWHERE\b', q, re.I):
        return re.sub(r'\bWHERE\b', 'WHERE table_schema = current_schema() AND', q, count=1, flags=re.I)
    m = re.search(r'\b(ORDER\s+BY|GROUP\s+BY|LIMIT)\b|;', q, re.I)
    if m:
        return q[:m.start()] + ' WHERE table_schema = current_schema() ' + q[m.start():]
    return q + ' WHERE table_schema = current_schema()'


def _filter_guarded_statements(
    sql_text: str,
    statement_guards: Optional[List[Dict[str, Any]]] = None,
    notices: Optional[List[str]] = None,
) -> str:
    """Skips statements marked SKIPPED or BLOCKED by ast_guard while keeping independent valid statements."""
    if not sql_text or not statement_guards:
        return sql_text
    blocked_indices = {
        g['index'] for g in statement_guards if g.get('status') in ('SKIPPED', 'BLOCKED')
    }
    if not blocked_indices:
        return sql_text
    from schema_differ import split_sql_statements
    stmts = split_sql_statements(sql_text)
    kept: List[str] = []
    for idx, stmt in enumerate(stmts):
        if idx in blocked_indices:
            guard = next((g for g in statement_guards if g.get('index') == idx), {})
            reason = '; '.join(guard.get('reasons') or [guard.get('status', 'SKIPPED')])
            if notices is not None:
                notices.append(f"Statement {idx + 1} ({guard.get('status')}): {reason}")
            continue
        kept.append(stmt.rstrip(';') + ';')
    return '\n'.join(kept)


def _skip_create_database_statements(sql_text: str, notices: Optional[List[str]] = None) -> str:
    """Comments out CREATE DATABASE / CREATE SCHEMA statements so scripts run cleanly inside the isolated schema."""
    if not sql_text or not re.search(r'(?i)\bCREATE\s+(?:DATABASE|SCHEMA)\b', sql_text):
        return sql_text
    cleaned = re.sub(
        r'(?im)\bCREATE\s+(?:DATABASE|SCHEMA)\b[^;]*;?',
        lambda m: f"-- [sandbox-skipped] {m.group(0).strip()}\n",
        sql_text,
    )
    if notices is not None:
        msg = "Skipped CREATE DATABASE/SCHEMA statement (sandbox executes in an isolated schema)."
        if msg not in notices:
            notices.append(msg)
    return cleaned


def _clause_affinity(cand_sql: str, ref_query: str, cand_cols: List[str], expected_cols: List[str]) -> int:
    """Tie-breaker when candidates have equal score_factor: picks the closest SQL structure."""
    c_up = (cand_sql or "").upper()
    r_up = (ref_query or "").upper()
    score = 0
    for kw in ("GROUP BY", "HAVING", "ORDER BY", "LIMIT", "WHERE", "DISTINCT", "JOIN"):
        in_c = kw in c_up
        in_r = kw in r_up
        if in_c and in_r:
            score += 3
        elif in_c != in_r:
            score -= 1
    if expected_cols and len(cand_cols) == len(expected_cols):
        score += 2
    return score


def _evaluate_candidates(
    runner: SandboxedSqlRunner,
    cand_queries: List[str],
    ref_query: str,
    expected_rows: List[Any],
    expected_cols: List[str],
    enforce_order: bool,
    enforce_col_names: bool,
    max_rows: int,
    question_tag: Optional[str] = None,
    allow_extra_columns: Optional[bool] = None,
    projection_policy: str = "flexible",
    extra_column_penalty: float = 0.15,
    selection_policy: str = "best_match"
) -> Tuple[Dict[str, Any], List[Any], List[str], float, bool, str]:
    """Evaluate candidate student SELECT/WITH queries using deterministic unit selection."""
    best_comp_res = None
    best_score_factor = -1.0
    best_affinity = -999
    best_actual_rows: List[Any] = []
    best_actual_cols: List[str] = []
    best_actual_time = 0.0
    best_actual_overflow = False
    best_err = None
    best_deduction = ""

    # Deterministic submission-unit selection
    filtered_candidates = cand_queries
    if question_tag:
        clean_tag = question_tag.strip().lower()
        tagged = [
            q for q in cand_queries
            if re.search(rf'--\s*@question\s+{re.escape(clean_tag)}\b', q, re.I)
            or re.search(rf'--\s*question\s*{re.escape(clean_tag)}\b', q, re.I)
        ]
        if tagged:
            filtered_candidates = tagged
        elif selection_policy == "tagged_only":
            return (
                {"passed": False, "score_factor": 0.0, "reason": f"Missing required -- @question {question_tag} tag.", "missing_rows": [], "extra_rows": [], "column_mismatch": False},
                [], [], 0.0, False, ""
            )

    if selection_policy == "single_statement" and len(filtered_candidates) > 1:
        return (
            {"passed": False, "score_factor": 0.0, "reason": f"Ambiguous submission: expected 1 statement, found {len(filtered_candidates)}.", "missing_rows": [], "extra_rows": [], "column_mismatch": False},
            [], [], 0.0, False, ""
        )
    if selection_policy == "ordered_script" and len(filtered_candidates) > 1:
        filtered_candidates = [filtered_candidates[-1]]

    for cand_sql in filtered_candidates:
        try:
            c_rows, c_cols, c_overflow, c_time = runner.execute_query(
                sql_query=cand_sql,
                max_rows=max_rows,
                is_student=True
            )
            c_comp = compare_query_results(
                actual_rows=c_rows,
                expected_rows=expected_rows,
                actual_columns=c_cols,
                expected_columns=expected_cols,
                enforce_order=enforce_order,
                enforce_column_names=enforce_col_names,
                allow_extra_columns=allow_extra_columns,
                projection_policy=projection_policy,
                extra_column_penalty=extra_column_penalty,
                max_allowed_rows=max_rows,
                has_overflow=c_overflow
            )

            if c_comp['passed']:
                matched, ast_factor, explanation = check_ast_concept_match(cand_sql, ref_query)
                if not matched and enforce_order and 'ORDER BY' in ref_query.upper() and 'ORDER BY' not in cand_sql.upper():
                    c_comp['passed'] = False
                    c_comp['score_factor'] = 0.0
                    c_comp['reason'] += " (Missing required ORDER BY clause)."

            affinity = _clause_affinity(cand_sql, ref_query, c_cols, expected_cols)
            if c_comp['score_factor'] > best_score_factor or (
                c_comp['score_factor'] == best_score_factor and affinity > best_affinity
            ):
                best_score_factor = c_comp['score_factor']
                best_affinity = affinity
                if not c_comp.get('passed') and isinstance(c_comp.get('mismatch_details'), dict):
                    c_comp['mismatch_details']['evaluatedQuery'] = cand_sql.strip()
                best_comp_res = c_comp
                best_actual_rows = c_rows
                best_actual_cols = c_cols
                best_actual_time = c_time
                best_actual_overflow = c_overflow
                best_deduction = ""
        except Exception as c_err:
            best_err = c_err
            r_rows, r_cols, r_overflow, r_time, notice = try_auto_repair_query(
                runner=runner,
                cand_sql=cand_sql,
                err_msg=str(c_err),
                expected_cols=expected_cols,
                max_rows=max_rows
            )
            if r_rows is not None:
                r_comp = compare_query_results(
                    actual_rows=r_rows,
                    expected_rows=expected_rows,
                    actual_columns=r_cols,
                    expected_columns=expected_cols,
                    enforce_order=enforce_order,
                    enforce_column_names=enforce_col_names,
                    allow_extra_columns=allow_extra_columns,
                    projection_policy=projection_policy,
                    extra_column_penalty=extra_column_penalty,
                    max_allowed_rows=max_rows,
                    has_overflow=r_overflow
                )
                if r_comp['passed']:
                    adj_factor = r_comp['score_factor']
                else:
                    adj_factor = 0.0

                if adj_factor > best_score_factor:
                    best_score_factor = adj_factor
                    r_comp['score_factor'] = adj_factor
                    r_comp['passed'] = adj_factor > 0
                    best_comp_res = r_comp
                    best_actual_rows = r_rows
                    best_actual_cols = r_cols
                    best_actual_time = r_time
                    best_actual_overflow = r_overflow
                    best_deduction = notice
                    continue

    if best_comp_res is not None:
        return best_comp_res, best_actual_rows, best_actual_cols, best_actual_time, best_actual_overflow, best_deduction

    return (
        {
            'passed': False,
            'score_factor': 0.0,
            'reason': f"Query execution error: {str(best_err)}" if best_err else "No matching query results.",
            'actual_count': 0,
            'expected_count': len(expected_rows) if expected_rows else 0,
            'mismatch_details': {'error': str(best_err)} if best_err else None
        },
        [], [], 0.0, False, ""
    )


def run_evaluation(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluates student SQL against manifest requirements and test cases."""
    job_id = payload.get('jobId', 'unknown')
    student_sql = payload.get('studentSql', '').strip()
    raw_manifest = payload.get('manifest', {})
    if isinstance(raw_manifest, list):
        manifest = {'testCases': raw_manifest}
    elif isinstance(raw_manifest, dict):
        manifest = raw_manifest
    else:
        manifest = {}

    mode = payload.get('mode') or manifest.get('mode')
    if not mode or mode not in ('query_only', 'script'):
        # Auto-detect mode if not explicitly specified
        dml_or_ddl = (
            'CREATE TABLE', 'ALTER TABLE', 'DROP TABLE', 'CREATE INDEX', 'CREATE VIEW',
            'UPDATE ', 'DELETE FROM', 'INSERT INTO', 'MERGE '
        )
        if any(kw in student_sql.upper() for kw in dml_or_ddl):
            mode = 'script'
        else:
            mode = 'query_only'

    # ── Step 0: Fault-Tolerant Pre-Parsing & Note Auto-Wrapping ──────
    raw_student_sql = student_sql
    _, sanitized_sql, preparse_diagnostics = sanitize_and_split_student_sql(student_sql)
    student_sql = sanitized_sql
    pruned_sql_for_llm = prune_bulk_inserts_for_llm(student_sql)

    alias_map = {}
    normalization_notices = []
    if mode == 'script':
        normalized_student_sql, alias_map, normalization_notices = normalize_student_ddl(student_sql, manifest)
        if alias_map and normalized_student_sql:
            student_sql = normalized_student_sql

    test_cases = manifest.get('testCases', [])
    # If no testCases array provided, synthesize a default test case from top-level manifest
    if not test_cases:
        test_cases = [{
            'name': 'Primary query verification',
            'kind': 'visible',
            'weight': 100,
            'setupSql': manifest.get('setupSql', ''),
            'referenceQuery': manifest.get('referenceQuery', ''),
            'enforceOrder': manifest.get('enforceOrder', False),
            'enforceColumnNames': manifest.get('enforceColumnNames', False)
        }]

    plan = build_evaluation_plan({**manifest, 'testCases': test_cases})
    if not plan['valid']:
        return {
            'status': 'EVALUATION_ERROR',
            'errorCategory': 'CONFIGURATION',
            'deterministicScore': None,
            'policyBlocked': False,
            'astAnalysis': {},
            'testResults': [],
            'rubricBreakdown': {},
            'executionMetrics': {'executionTimeMs': 0, 'testCount': 0, 'plan': plan},
            'rawStudentSql': raw_student_sql,
            'prunedStudentSql': pruned_sql_for_llm,
            'preparseDiagnostics': preparse_diagnostics,
            'normalizationNotices': normalization_notices,
            'scriptErrors': [],
            'error': '; '.join(plan['errors'])
        }
    if len(plan['ordered_test_indices']) == len(test_cases):
        test_cases = [test_cases[i] for i in plan['ordered_test_indices']]

    # ── Step 1: AST Guard & Policy Inspection ─────────────────────────
    ast_res = validate_sql_ast(
        sql_text=student_sql,
        mode=mode,
        manifest=manifest,
        dialect=manifest.get('dialect', 'postgres')
    )

    if not ast_res['valid_syntax'] or ast_res.get('forbidden_detected'):
        security_prefixes = (
            'FORBIDDEN_', 'CROSS_SCHEMA_', 'SELECT_INTO_', 'TABLE_LOCK_',
            'EXPLAIN_', 'DATA_MODIFYING_CTE_', 'AST_MAX_DEPTH_', 'PAYLOAD_TOO_LARGE'
        )
        policy_blocked = any(
            str(item).startswith(security_prefixes)
            for item in (ast_res.get('forbidden_detected') or [])
        )
        forbidden_list = ast_res.get('forbidden_detected') or []
        err_cat = 'SECURITY_POLICY' if policy_blocked else ('NOT_EVALUABLE' if 'EMPTY_SUBMISSION' in forbidden_list else 'STUDENT_SQL')
        return {
            'status': 'AST_ERROR',
            'errorCategory': err_cat,
            'deterministicScore': None if err_cat == 'NOT_EVALUABLE' else 0,
            'policyBlocked': policy_blocked,
            'astAnalysis': ast_res,
            'testResults': [{
                'name': 'AST & Syntax Validation',
                'passed': False,
                'kind': 'visible',
                'weight': 100,
                'score': 0,
                'reason': ast_res.get('ast_error') or f"Forbidden construct detected: {ast_res.get('forbidden_detected')}"
            }],
            'rubricBreakdown': {'Syntax & AST Validation': 0},
            'executionMetrics': {'executionTimeMs': 0},
            'rawStudentSql': raw_student_sql,
            'prunedStudentSql': pruned_sql_for_llm,
            'preparseDiagnostics': preparse_diagnostics,
            'error': ast_res.get('ast_error')
        }

    # ── Step 2: Sandboxed PostgreSQL Execution ─────────────────────────
    test_results: List[Dict[str, Any]] = []
    script_errors: List[str] = list(ast_res.get('partial_syntax_errors') or [])
    total_weight = sum(t.get('weight', 10) for t in test_cases) or 100
    earned_weight = 0.0
    total_exec_time = 0.0

    manifest_schema = (manifest.get('schema') or '').strip()
    manifest_setup = (manifest.get('setupSql') or '').strip()
    parts = []
    if manifest_schema:
        parts.append(manifest_schema if manifest_schema.endswith(';') else manifest_schema + ';')
    if manifest_setup:
        parts.append(manifest_setup if manifest_setup.endswith(';') else manifest_setup + ';')
    global_setup = '\n'.join(parts)

    has_custom_tc_setup = any(tc.get('setupSql', '').strip() for tc in test_cases)

    execution_profile = manifest.get('executionProfile') or ('ddl_schema' if mode == 'script' else 'query_only')

    # Fast path: without custom test setup, provision an ephemeral schema once,
    # load fixture once, then verify all test cases against it (massive WAN speedup and zero lock contention)
    if not has_custom_tc_setup:
        try:
            with SandboxedSqlRunner(job_id=f"{job_id}_main", execution_profile=execution_profile) as runner:
                setup_tables = set(re.findall(r'\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[a-zA-Z0-9_"]+\.)?"?([a-zA-Z0-9_]+)"?', global_setup, re.I))
                student_tables = set(re.findall(r'\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[a-zA-Z0-9_"]+\.)?"?([a-zA-Z0-9_]+)"?', student_sql, re.I))
                ref_script_src = manifest.get('referenceScript') or manifest.get('referenceSql') or manifest.get('referenceDdl') or ''
                ref_tables = set(re.findall(r'\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[a-zA-Z0-9_"]+\.)?"?([a-zA-Z0-9_]+)"?', ref_script_src, re.I))
                student_redeclares_setup = mode == 'script' and bool(setup_tables & student_tables)
                student_custom_ref_dataset = mode == 'script' and not global_setup.strip() and bool(ref_tables & student_tables)

                expected_tbls = set(extract_expected_tables(manifest)) | ref_tables
                submitted_tbls = {
                    t.lower() for s_pref, t in re.findall(
                        r'\b(?:FROM|JOIN|INTO|TABLE|UPDATE)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:([a-zA-Z0-9_"]+)\.)?"?([a-zA-Z_][a-zA-Z0-9_]*)"?',
                        raw_student_sql,
                        re.I
                    )
                    if s_pref.lower().strip('"') not in ('information_schema', 'pg_catalog')
                    and t.lower() not in ('information_schema', 'pg_catalog', 'pg_indexes', 'dual', 'exists', 'not', 'select', 'create', 'database', 'schema', 'table')
                }
                if expected_tbls and submitted_tbls and not (expected_tbls & submitted_tbls) and not alias_map:
                    normalization_notices.append(
                        f"Wrong assignment or table mismatch: you submitted tables {sorted(submitted_tbls)}, but this assignment expects {sorted(expected_tbls)}."
                    )
                has_schema_ddl_tests = any(
                    tc.get('validationType') == 'schema_ddl'
                    or tc.get('assertionType') == 'schema_definition'
                    or 'information_schema.' in (tc.get('referenceQuery') or '').lower()
                    or 'pg_indexes' in (tc.get('referenceQuery') or '').lower()
                    for tc in test_cases
                )
                if not student_redeclares_setup:
                    fixture_to_load = global_setup
                    if not fixture_to_load.strip() and not student_tables and not has_schema_ddl_tests and ref_script_src.strip():
                        from schema_differ import split_sql_statements
                        fixture_to_load = "\n".join(
                            s.rstrip(";") + ";" for s in split_sql_statements(ref_script_src)
                            if re.match(r"^\s*(?:CREATE|INSERT)\b", s, re.I)
                        )
                    if fixture_to_load.strip():
                        with ExecutionWatchdog(runner, deadline_seconds=15.0):
                            runner.load_fixture(fixture_to_load)

                ref_runner = None
                inferred_col_mapping = infer_column_mapping(
                    student_sql,
                    global_setup + '\n' + (ref_script_src or '')
                ) if student_tables else {}
                from schema_differ import split_sql_statements
                stmts = split_sql_statements(student_sql)
                cand_queries = [s.strip() for s in stmts if re.match(r'^(SELECT|WITH)\b', _strip_leading_comments(s), re.I)]
                scratchpad = [s.strip() for s in stmts if not re.match(r'^(SELECT|WITH)\b', _strip_leading_comments(s), re.I)]
                scratchpad_loaded = False

                if mode == 'script':
                    exec_student_sql = _skip_create_database_statements(student_sql, normalization_notices)
                    exec_student_sql = _filter_guarded_statements(exec_student_sql, ast_res.get('statement_guards'), normalization_notices)
                    script_time = runner.execute_script(exec_student_sql, preserve_create=True, is_student=True)
                    total_exec_time += script_time
                    script_errors.extend(runner.last_script_errors)

                    # Check if a reference script needs to run in its own clean schema
                    ref_script = manifest.get('referenceScript') or manifest.get('referenceSql') or manifest.get('referenceDdl')
                    if ref_script:
                        try:
                            ref_runner = SandboxedSqlRunner(job_id=f"{job_id}_ref_main", execution_profile='ddl_schema')
                            ref_runner.__enter__()
                            if global_setup.strip() and not (ref_tables & setup_tables):
                                ref_runner.load_fixture(global_setup)
                            ref_runner.execute_script(ref_script)
                        except Exception as ref_setup_err:
                            logger.warning(f"Failed to execute unified reference script: {ref_setup_err}")
                            ref_runner = None
                else:
                    if not cand_queries:
                        cand_queries = [student_sql.strip()]

                    # Only pre-load student scratchpad DDL/DML if no teacher fixture exists;
                    # otherwise keep the clean manifest dataset isolated and lazy-load only on missing relation/column.
                    if scratchpad and not global_setup.strip():
                        try:
                            clean_scratch = [
                                re.sub(r'\bCREATE\s+TABLE\s+(?!IF\s+NOT\s+EXISTS\b)', 'CREATE TABLE IF NOT EXISTS ', s.rstrip(';') + ';', flags=re.I)
                                for s in scratchpad
                            ]
                            runner.load_fixture("\n".join(clean_scratch))
                            scratchpad_loaded = True
                        except Exception as sc_err:
                            logger.info(f"Student scratchpad load notice: {sc_err}")

                try:
                    for idx, tc in enumerate(test_cases):
                        test_id = tc.get('test_id') or tc.get('id') or f"tc_{idx + 1}"
                        test_name = tc.get('name', f"Test Case {idx + 1}")
                        test_kind = tc.get('kind', 'visible')
                        weight = tc.get('weight', 10)
                        applicability = str(tc.get('applicability') or ('MANUAL_REVIEW' if tc.get('manualReview') else 'APPLICABLE')).upper()
                        if applicability == 'NOT_APPLICABLE':
                            total_weight = max(0, total_weight - weight)
                            test_results.append({
                                'test_id': test_id,
                                **({'criterion_id': tc.get('criterion_id')} if tc.get('criterion_id') else {}),
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': 0,
                                'passed': True,
                                'applicability': 'NOT_APPLICABLE',
                                'source': 'student',
                                'reason': 'Not applicable to this assignment.',
                                'actualRowCount': 0,
                                'expectedRowCount': 0,
                                'executionTimeMs': 0,
                                'mismatchDetails': None,
                            })
                            continue
                        if applicability == 'MANUAL_REVIEW':
                            test_results.append({
                                'test_id': test_id,
                                **({'criterion_id': tc.get('criterion_id')} if tc.get('criterion_id') else {}),
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': 0,
                                'passed': False,
                                'applicability': 'MANUAL_REVIEW',
                                'source': 'student',
                                'reason': 'Requires manual facilitator review.',
                                'actualRowCount': 0,
                                'expectedRowCount': 0,
                                'executionTimeMs': 0,
                                'mismatchDetails': None,
                            })
                            continue
                        ref_query = tc.get('referenceQuery') or ''
                        if not ref_query and idx > 0 and any(kw in test_name.lower() for kw in ['confirm', 'verify', 'second', 'pagination', 'output', 'result']):
                            ref_query = test_cases[idx - 1].get('referenceQuery') or manifest.get('referenceQuery', '')
                        elif not ref_query:
                            ref_query = manifest.get('referenceQuery', '')
                        ref_query = _scope_catalog_query(ref_query)
                        enforce_order = tc.get('enforceOrder', False)
                        enforce_col_names = tc.get('enforceColumnNames', False)
                        max_rows = tc.get('maxRows', 5000)

                        # Phase 2: Stored Functions & Procedures
                        if test_kind in ('procedure', 'function', 'routine') or tc.get('routineName') or tc.get('invocations'):
                            res = evaluate_routine_test_case(runner=runner, ref_runner=ref_runner, tc=tc, schema_name=runner.schema_name)
                            tc_score = round(weight * res['score_factor'], 2)
                            earned_weight += tc_score
                            test_results.append({
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': tc_score,
                                'passed': res['passed'],
                                'reason': res['reason'],
                                'actualRowCount': res.get('passed_invocations', 0),
                                'expectedRowCount': res.get('total_invocations', 0),
                                'executionTimeMs': 0.0,
                                'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                            })
                            continue

                        # Phase 3: Trigger Event Simulation
                        if test_kind == 'trigger' or tc.get('triggerName') or tc.get('events'):
                            res = evaluate_trigger_test_case(runner=runner, ref_runner=ref_runner, tc=tc, schema_name=runner.schema_name)
                            tc_score = round(weight * res['score_factor'], 2)
                            earned_weight += tc_score
                            test_results.append({
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': tc_score,
                                'passed': res['passed'],
                                'reason': res['reason'],
                                'actualRowCount': res.get('passed_events', 0),
                                'expectedRowCount': res.get('total_events', 0),
                                'executionTimeMs': 0.0,
                                'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                            })
                            continue

                        # Phase 4: Multi-Session Concurrency & Transactions (TCL)
                        if test_kind in ('transaction', 'concurrency', 'tcl') or tc.get('steps'):
                            res = evaluate_transaction_test_case(runner=runner, ref_runner=ref_runner, tc=tc, schema_name=runner.schema_name)
                            tc_score = round(weight * res['score_factor'], 2)
                            earned_weight += tc_score
                            test_results.append({
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': tc_score,
                                'passed': res['passed'],
                                'reason': res['reason'],
                                'actualRowCount': 1 if res['passed'] else 0,
                                'expectedRowCount': 1,
                                'executionTimeMs': 0.0,
                                'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                            })
                            continue

                        # Phase 4: Roles, Permissions & RLS (DCL)
                        if test_kind in ('dcl', 'permission', 'rls', 'role') or tc.get('allowedStatements') or tc.get('prohibitedStatements'):
                            res = evaluate_dcl_test_case(runner=runner, tc=tc, schema_name=runner.schema_name)
                            tc_score = round(weight * res['score_factor'], 2)
                            earned_weight += tc_score
                            test_results.append({
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': tc_score,
                                'passed': res['passed'],
                                'reason': res['reason'],
                                'actualRowCount': res.get('passed_checks', 0),
                                'expectedRowCount': res.get('total_checks', 0),
                                'executionTimeMs': 0.0,
                                'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                            })
                            continue

                        try:
                            if mode == 'script':
                                if tc.get('requireStudentSelect') and not cand_queries:
                                    comp_res = {
                                        'passed': False,
                                        'score_factor': 0.0,
                                        'reason': 'Required SELECT query missing from student submission.',
                                        'actual_count': 0,
                                        'expected_count': 0,
                                        'mismatch_details': {'error': 'MISSING_STUDENT_SELECT'},
                                    }
                                    actual_time = 0.0
                                    deduction_reason = ''
                                    score_factor = 0.0
                                    tc_score = 0.0
                                    earned_weight += tc_score
                                    test_results.append({
                                        'test_id': test_id,
                                        **({'criterion_id': tc.get('criterion_id')} if tc.get('criterion_id') else {}),
                                        'name': test_name,
                                        'kind': test_kind,
                                        'weight': weight,
                                        'score': tc_score,
                                        'passed': False,
                                        'applicability': applicability,
                                        'source': 'student',
                                        'reason': comp_res['reason'],
                                        'actualRowCount': 0,
                                        'expectedRowCount': 0,
                                        'executionTimeMs': 0.0,
                                        'mismatchDetails': comp_res['mismatch_details'] if test_kind == 'visible' else None,
                                    })
                                    continue
                                ref_exec_err = None
                                try:
                                    explicit_sm = manifest.get('schemaMapping')
                                    if isinstance(explicit_sm, dict) and inferred_col_mapping:
                                        merged_cols = {**inferred_col_mapping.get('columns', {}), **(explicit_sm.get('columns') or {})}
                                        schema_mapping = {**explicit_sm, 'columns': merged_cols}
                                    else:
                                        schema_mapping = explicit_sm or inferred_col_mapping or None
                                    rewritten_ref = rewrite_query_with_schema_mapping(ref_query, schema_mapping)
                                    actual_rows, actual_cols, actual_overflow, actual_time = runner.execute_query(
                                        sql_query=rewritten_ref,
                                        max_rows=max_rows,
                                        is_student=False
                                    )
                                    total_exec_time += actual_time
                                except Exception as rq_err:
                                    ref_exec_err = rq_err
                                    actual_rows, actual_cols, actual_overflow, actual_time = [], [], False, 0.0

                                # If actual_rows is empty for catalog query, check runtime fuzzy table match
                                is_catalog_query = any(k in (ref_query or '').lower() for k in ['information_schema', 'pg_catalog', 'pg_indexes', 'pg_views', 'pg_tables', 'current_schema()'])
                                typo_matched = False
                                matched_table_name = None

                                if is_catalog_query and len(actual_rows) == 0:
                                    try:
                                        # Case-insensitive fallback for double-quoted uppercase identifiers (e.g. "CORPORATE_STORES")
                                        ci_query = re.sub(
                                            r"(\b(?:[a-zA-Z_][a-zA-Z0-9_]*\.)?table_name)\s*=\s*'([^']+)'",
                                            lambda m: f"LOWER({m.group(1)}) = '{m.group(2).lower()}'",
                                            ref_query,
                                            flags=re.I
                                        )
                                        ci_query = re.sub(
                                            r"(\b(?:[a-zA-Z_][a-zA-Z0-9_]*\.)?table_name)\s+IN\s*\(([^)]+)\)",
                                            lambda m: f"LOWER({m.group(1)}) IN ({m.group(2).lower()})",
                                            ci_query,
                                            flags=re.I
                                        )
                                        if ci_query != ref_query:
                                            ci_rows, ci_cols, ci_overflow, _ = runner.execute_query(
                                                sql_query=ci_query,
                                                max_rows=max_rows,
                                                is_student=False
                                            )
                                            if len(ci_rows) > 0:
                                                id_cols = {
                                                    i for i, col in enumerate(ci_cols)
                                                    if col.lower() in ('table_name', 'column_name', 'foreign_table', 'foreign_column', 'referenced_table', 'referenced_column', 'constraint_name')
                                                }
                                                actual_rows = [
                                                    tuple(c.lower() if (i in id_cols and isinstance(c, str)) else c for i, c in enumerate(row))
                                                    for row in ci_rows
                                                ]
                                                actual_cols = ci_cols
                                                actual_overflow = ci_overflow
                                    except Exception as ci_err:
                                        logger.warning(f"Case-insensitive catalog lookup failed: {ci_err}")

                                if is_catalog_query and len(actual_rows) == 0:
                                    try:
                                        cat_rows, _, _, _ = runner.execute_query(
                                            sql_query="SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema();",
                                            max_rows=100,
                                            is_student=False
                                        )
                                        existing_tables = [r[0] for r in cat_rows]
                                        for m in re.finditer(r"table_name\s*=\s*['\"]([a-zA-Z0-9_]+)['\"]", ref_query, re.I):
                                            target_tbl = m.group(1).lower()
                                            for ex_tbl in existing_tables:
                                                sim = compute_name_similarity(ex_tbl, target_tbl)
                                                if sim >= 0.8:
                                                    fixed_query = re.sub(
                                                        rf"table_name\s*=\s*['\"]{re.escape(m.group(1))}['\"]",
                                                        f"table_name = '{ex_tbl}'",
                                                        ref_query,
                                                        flags=re.I
                                                    )
                                                    retry_rows, retry_cols, retry_overflow, _ = runner.execute_query(
                                                        sql_query=fixed_query,
                                                        max_rows=max_rows,
                                                        is_student=False
                                                    )
                                                    if len(retry_rows) > 0:
                                                        actual_rows = retry_rows
                                                        actual_cols = retry_cols
                                                        typo_matched = True
                                                        matched_table_name = ex_tbl
                                                        break
                                            if typo_matched:
                                                break
                                    except Exception as cat_err:
                                        logger.warning(f"Runtime fuzzy catalog lookup failed: {cat_err}")

                                has_student_inserts = bool(re.search(r'\bINSERT\s+INTO\b', student_sql, re.I))
                                if (
                                    ((student_redeclares_setup and len(actual_rows) > 0) or (student_custom_ref_dataset and not runner.last_script_errors and len(actual_rows) > 0))
                                    and has_student_inserts
                                    and ref_exec_err is None
                                    and not is_catalog_query
                                ):
                                    expected_rows, expected_cols = actual_rows, actual_cols
                                elif ref_runner:
                                    expected_rows, expected_cols, _, _ = ref_runner.execute_query(
                                        sql_query=ref_query,
                                        max_rows=max_rows,
                                        is_student=False
                                    )
                                else:
                                    expected_rows = tc.get('expectedRows')
                                    expected_cols = tc.get('expectedColumns')

                                if is_catalog_query and 'pg_indexes' in (ref_query or '').lower():
                                    _strip_slot = lambda rows: [
                                        tuple(re.sub(r'\beval_slot_\d+_\d+_[a-zA-Z0-9_]+\.', '', c) if isinstance(c, str) else c for c in row)
                                        for row in (rows or [])
                                    ]
                                    actual_rows = _strip_slot(actual_rows)
                                    if expected_rows is not None:
                                        expected_rows = _strip_slot(expected_rows)

                                if expected_rows is None or (is_catalog_query and len(expected_rows) == 0 and len(actual_rows) > 0):
                                    if is_catalog_query:
                                        is_falsy_scalar_catalog = (
                                            len(actual_rows) == 1
                                            and len(actual_rows[0]) == 1
                                            and actual_rows[0][0] in (False, 0, 'false', 'f', None)
                                        )
                                        if len(actual_rows) > 0 and not is_falsy_scalar_catalog:
                                            expected_rows = actual_rows
                                            expected_cols = actual_cols
                                        else:
                                            expected_rows = [[True]] if (is_falsy_scalar_catalog and isinstance(actual_rows[0][0], bool)) else [['<expected_schema_objects_not_found>']]
                                            expected_cols = actual_cols or ['status']
                                    elif ref_exec_err is not None:
                                        expected_rows = []
                                        expected_cols = []
                                    else:
                                        # Never manufacture expected results from student results
                                        expected_rows = None
                                        expected_cols = None

                                allow_extra_cols = tc.get('allowExtraColumns', manifest.get('allowExtraColumns'))
                                proj_policy = tc.get('projectionPolicy', manifest.get('projectionPolicy', 'flexible'))
                                extra_col_pen = tc.get('extraColumnPenalty', manifest.get('extraColumnPenalty', 0.15))

                                is_ddl_smoke_check = (
                                    tc.get('validationType') == 'schema_ddl'
                                    or bool(re.match(r'^SELECT\s+1(?:\s+AS\s+[a-zA-Z_][a-zA-Z0-9_]*)?$', ref_query.strip().rstrip(';'), re.I))
                                )
                                is_state_check = (
                                    tc.get('assertionType') == 'database_state'
                                    or tc.get('validationType') == 'db_state'
                                    or any(kw in test_name.lower() for kw in ('data insertion', 'dml record', 'table record', 'database state', 'seed record'))
                                )
                                if expected_rows is None and re.match(r'^SELECT\s+1(?:\s+AS\s+[a-zA-Z_][a-zA-Z0-9_]*)?$', ref_query.strip().rstrip(';'), re.I) and actual_rows:
                                    expected_rows = actual_rows
                                    expected_cols = actual_cols
                                if not is_catalog_query and expected_rows is None:
                                    comp_res = {
                                        'passed': False,
                                        'score_factor': 0.0,
                                        'reason': 'Evaluation configuration error: assignment manifest is missing referenceScript or expectedRows.',
                                        'actual_count': len(actual_rows),
                                        'expected_count': 0,
                                        'mismatch_details': {'error': 'EVALUATION_CONFIGURATION_ERROR'}
                                    }
                                    cand_deduction = ""
                                elif not is_catalog_query and not is_ddl_smoke_check and not is_state_check and cand_queries:
                                    comp_res, actual_rows, actual_cols, cand_time, actual_overflow, cand_deduction = _evaluate_candidates(
                                        runner=runner,
                                        cand_queries=cand_queries,
                                        ref_query=ref_query,
                                        expected_rows=expected_rows or [],
                                        expected_cols=expected_cols or [],
                                        enforce_order=enforce_order,
                                        enforce_col_names=enforce_col_names,
                                        max_rows=max_rows,
                                        question_tag=tc.get('questionId') or f"Q{idx + 1}",
                                        allow_extra_columns=allow_extra_cols,
                                        projection_policy=proj_policy,
                                        extra_column_penalty=extra_col_pen
                                    )
                                    total_exec_time += cand_time
                                elif (
                                    not is_catalog_query
                                    and not is_ddl_smoke_check
                                    and tc.get('assertionType') != 'database_state'
                                    and tc.get('validationType') != 'db_state'
                                    and not cand_queries
                                    and global_setup.strip()
                                    and not student_redeclares_setup
                                    and not re.search(r'(?:^|;)\s*(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE\s+[a-zA-Z0-9_."]+\s+SET|MERGE\s+INTO)\b', student_sql, re.I)
                                ):
                                    comp_res = {
                                        'passed': False,
                                        'score_factor': 0.0,
                                        'reason': 'No SELECT query submitted for this test case.',
                                        'actual_count': 0,
                                        'expected_count': len(expected_rows or []),
                                        'mismatch_details': {'error': 'MISSING_SELECT_QUERY'}
                                    }
                                    cand_deduction = ""
                                elif ref_exec_err is not None:
                                    comp_res = {
                                        'passed': False,
                                        'score_factor': 0.0,
                                        'reason': f"Reference check failed on student schema: {ref_exec_err}",
                                        'actual_count': 0,
                                        'expected_count': len(expected_rows or []),
                                        'mismatch_details': {'error': str(ref_exec_err)}
                                    }
                                    cand_deduction = ""
                                else:
                                    comp_res = compare_query_results(
                                        actual_rows=actual_rows,
                                        expected_rows=expected_rows,
                                        actual_columns=actual_cols,
                                        expected_columns=expected_cols,
                                        enforce_order=enforce_order,
                                        enforce_column_names=enforce_col_names,
                                        allow_extra_columns=allow_extra_cols,
                                        projection_policy=proj_policy,
                                        extra_column_penalty=extra_col_pen,
                                        max_allowed_rows=max_rows,
                                        has_overflow=actual_overflow
                                    )
                                    cand_deduction = ""

                                score_factor = comp_res['score_factor']
                                has_naming_deduction = False
                                deduction_reason = cand_deduction

                                if comp_res['passed']:
                                    matched_rep = None
                                    for rep in runner.repairs_applied:
                                        t_name = rep.get('table_name')
                                        if t_name and (t_name in ref_query.lower() or t_name in test_name.lower()):
                                            matched_rep = rep
                                            break

                                    if matched_rep:
                                        is_fk_tc = any(kw in test_name.lower() for kw in ['foreign key', 'constraint', 'relationship'])
                                        rep_type = matched_rep.get('repair_type', '')
                                        if is_fk_tc and rep_type != 'UNDECLARED_FK_COLUMN':
                                            pass
                                        else:
                                            cand_deduction += f" (Notice: Syntax issue on table '{matched_rep['table_name']}')."
                                    else:
                                        is_exec_tc = any(kw in test_name.lower() for kw in ['script execution', 'dependency ordering', 'execution', 'sequential', 'ordering'])
                                        if is_exec_tc and runner.repairs_applied:
                                            num_rep = len(runner.repairs_applied)
                                            cand_deduction += f" (Notice: Script had {num_rep} statement issue(s))."

                                    for tbl_name, info in alias_map.items():
                                        if tbl_name in ref_query.lower() or info['canonical'] in ref_query.lower():
                                            cand_deduction += f" (Mapped table '{info['original']}' -> '{info['canonical']}')"
                                            break
                                    if typo_matched:
                                        cand_deduction += f" (Matched table '{matched_table_name}')"

                                    deduction_reason = cand_deduction

                            else:
                                # Mode == 'query_only'
                                allow_extra_cols = tc.get('allowExtraColumns', manifest.get('allowExtraColumns'))
                                proj_policy = tc.get('projectionPolicy', manifest.get('projectionPolicy', 'flexible'))
                                extra_col_pen = tc.get('extraColumnPenalty', manifest.get('extraColumnPenalty', 0.0))
                                if tc.get('expectedRows') is not None:
                                    expected_rows = tc.get('expectedRows')
                                    expected_cols = tc.get('expectedColumns')
                                else:

                                    try:
                                        expected_rows, expected_cols, _, _ = runner.execute_query(
                                            sql_query=ref_query,
                                            max_rows=max_rows,
                                            is_student=False
                                        )
                                    except Exception as ref_err:
                                        logger.warning(f"Error executing reference query: {ref_err}")
                                        expected_rows = tc.get('expectedRows') or []
                                        expected_cols = tc.get('expectedColumns') or []

                                comp_res, actual_rows, actual_cols, actual_time, actual_overflow, deduction_reason = _evaluate_candidates(
                                    runner=runner,
                                    cand_queries=cand_queries,
                                    ref_query=ref_query,
                                    expected_rows=expected_rows,
                                    expected_cols=expected_cols,
                                    enforce_order=enforce_order,
                                    enforce_col_names=enforce_col_names,
                                    max_rows=max_rows,
                                    question_tag=tc.get('questionId') or f"Q{idx + 1}",
                                    allow_extra_columns=allow_extra_cols,
                                    projection_policy=proj_policy,
                                    extra_column_penalty=extra_col_pen
                                )

                                # Mode B — Custom Student Data:
                                # If query failed due to missing relation/column, load student scratchpad/schema
                                # and re-evaluate reference logic against the student's actual dataset!
                                err_text = str((comp_res.get('mismatch_details') or {}).get('error', '')).lower()
                                if (
                                    not comp_res['passed']
                                    and scratchpad
                                    and not scratchpad_loaded
                                    and ('does not exist' in err_text or 'undefined' in err_text)
                                ):
                                    try:
                                        clean_scratch = [
                                            re.sub(r'\bCREATE\s+TABLE\s+(?!IF\s+NOT\s+EXISTS\b)', 'CREATE TABLE IF NOT EXISTS ', s.rstrip(';') + ';', flags=re.I)
                                            for s in scratchpad
                                        ]
                                        runner.load_fixture("\n".join(clean_scratch))
                                        scratchpad_loaded = True

                                        # Recompute expected_rows by running teacher's reference logic on student's custom dataset
                                        try:
                                            schema_mapping = manifest.get('schemaMapping')
                                            rewritten_ref = rewrite_query_with_schema_mapping(ref_query, schema_mapping)
                                            expected_rows, expected_cols, _, _ = runner.execute_query(
                                                sql_query=rewritten_ref,
                                                max_rows=max_rows,
                                                is_student=False
                                            )
                                        except Exception as ref_custom_err:
                                            logger.info(f"Notice executing reference query on student dataset: {ref_custom_err}")

                                        comp_res, actual_rows, actual_cols, actual_time, actual_overflow, deduction_reason = _evaluate_candidates(
                                            runner=runner,
                                            cand_queries=cand_queries,
                                            ref_query=ref_query,
                                            expected_rows=expected_rows,
                                            expected_cols=expected_cols,
                                            enforce_order=enforce_order,
                                            enforce_col_names=enforce_col_names,
                                            max_rows=max_rows,
                                            question_tag=tc.get('questionId') or f"Q{idx + 1}",
                                            allow_extra_columns=allow_extra_cols,
                                            projection_policy=proj_policy,
                                            extra_column_penalty=extra_col_pen
                                        )
                                    except Exception as sc_err:
                                        logger.info(f"Student scratchpad lazy-load notice: {sc_err}")

                                total_exec_time += actual_time
                                score_factor = comp_res['score_factor']

                            tc_score = round(weight * score_factor, 2)
                            earned_weight += tc_score

                            test_results.append({
                                'test_id': test_id,
                                **({'criterion_id': tc.get('criterion_id')} if tc.get('criterion_id') else {}),
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': tc_score,
                                'passed': comp_res['passed'],
                                'applicability': applicability,
                                'source': 'student',
                                'reason': comp_res['reason'] + deduction_reason,
                                'actualRowCount': comp_res['actual_count'],
                                'expectedRowCount': comp_res['expected_count'],
                                'executionTimeMs': actual_time,
                                'mismatchDetails': comp_res.get('mismatch_details') if test_kind == 'visible' else None
                            })
                        except Exception as tc_err:
                            logger.error(f"Error executing test '{test_name}': {tc_err}")
                            err_code = 'EVALUATION_CONFIGURATION_ERROR' if isinstance(tc_err, ConfigurationError) else (
                                'EVALUATION_SECURITY_POLICY_ERROR' if isinstance(tc_err, SecurityPolicyError) else 'EVALUATION_INFRA_ERROR'
                            )
                            test_results.append({
                                'test_id': test_id,
                                **({'criterion_id': tc.get('criterion_id')} if tc.get('criterion_id') else {}),
                                'name': test_name,
                                'kind': test_kind,
                                'weight': weight,
                                'score': 0,
                                'passed': False,
                                'applicability': applicability,
                                'source': 'student',
                                'reason': f"Database execution error: {str(tc_err)}",
                                'actualRowCount': 0,
                                'expectedRowCount': 0,
                                'executionTimeMs': 0,
                                'mismatchDetails': {'error': err_code}
                            })
                finally:
                    if ref_runner:
                        try:
                            ref_runner.__exit__(None, None, None)
                        except Exception:
                            pass
        except Exception as main_err:
            logger.error(f"Unified runner execution error: {main_err}")
            err_code = 'EVALUATION_CONFIGURATION_ERROR' if isinstance(main_err, ConfigurationError) else (
                'EVALUATION_SECURITY_POLICY_ERROR' if isinstance(main_err, SecurityPolicyError) else 'EVALUATION_INFRA_ERROR'
            )
            for idx, tc in enumerate(test_cases):
                test_results.append({
                    'test_id': tc.get('test_id') or tc.get('id') or f"tc_{idx + 1}",
                    'name': tc.get('name', 'Test Case'),
                    'kind': tc.get('kind', 'visible'),
                    'weight': tc.get('weight', 10),
                    'score': 0,
                    'passed': False,
                    'applicability': 'APPLICABLE',
                    'source': 'student',
                    'reason': f"Database execution error: {str(main_err)}",
                    'actualRowCount': 0,
                    'expectedRowCount': 0,
                    'executionTimeMs': 0,
                    'mismatchDetails': {'error': err_code}
                })
    else:
        # Standard isolated per-test sandbox runner (for query_only mode or custom tc setup)
        for idx, tc in enumerate(test_cases):
            test_id = tc.get('test_id') or tc.get('id') or f"tc_{idx + 1}"
            test_name = tc.get('name', f"Test Case {idx + 1}")
            test_kind = tc.get('kind', 'visible')
            weight = tc.get('weight', 10)
            tc_setup = tc.get('setupSql', '')
            ref_query = tc.get('referenceQuery') or ''
            if not ref_query and idx > 0 and any(kw in test_name.lower() for kw in ['confirm', 'verify', 'second', 'pagination', 'output', 'result']):
                ref_query = test_cases[idx - 1].get('referenceQuery') or manifest.get('referenceQuery', '')
            elif not ref_query:
                ref_query = manifest.get('referenceQuery', '')
            enforce_order = tc.get('enforceOrder', False)
            enforce_col_names = tc.get('enforceColumnNames', False)
            max_rows = tc.get('maxRows', 5000)

            try:
                with SandboxedSqlRunner(job_id=f"{job_id}_{idx}", execution_profile=execution_profile) as runner:
                    with ExecutionWatchdog(runner, deadline_seconds=10.0):
                        full_setup = global_setup + '\n' + tc_setup
                        runner.load_fixture(full_setup)

                    if mode == 'script':
                        from schema_differ import split_sql_statements
                        exec_student_sql = _skip_create_database_statements(student_sql, normalization_notices)
                        exec_student_sql = _filter_guarded_statements(exec_student_sql, ast_res.get('statement_guards'), normalization_notices)
                        stmts = split_sql_statements(exec_student_sql)
                        cand_queries = [s.strip() for s in stmts if re.match(r'^\s*(SELECT|WITH)\b', s, re.I)]
                        runner.execute_script(exec_student_sql, preserve_create=True, is_student=True)
                        script_errors.extend(runner.last_script_errors)

                    # Phase 2: Stored Functions & Procedures
                    if test_kind in ('procedure', 'function', 'routine') or tc.get('routineName') or tc.get('invocations'):
                        res = evaluate_routine_test_case(runner=runner, tc=tc, schema_name=runner.schema_name)
                        tc_score = round(weight * res['score_factor'], 2)
                        earned_weight += tc_score
                        test_results.append({
                            'name': test_name,
                            'kind': test_kind,
                            'weight': weight,
                            'score': tc_score,
                            'passed': res['passed'],
                            'reason': res['reason'],
                            'actualRowCount': res.get('passed_invocations', 0),
                            'expectedRowCount': res.get('total_invocations', 0),
                            'executionTimeMs': 0.0,
                            'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                        })
                        continue

                    # Phase 3: Trigger Event Simulation
                    if test_kind == 'trigger' or tc.get('triggerName') or tc.get('events'):
                        res = evaluate_trigger_test_case(runner=runner, tc=tc, schema_name=runner.schema_name)
                        tc_score = round(weight * res['score_factor'], 2)
                        earned_weight += tc_score
                        test_results.append({
                            'name': test_name,
                            'kind': test_kind,
                            'weight': weight,
                            'score': tc_score,
                            'passed': res['passed'],
                            'reason': res['reason'],
                            'actualRowCount': res.get('passed_events', 0),
                            'expectedRowCount': res.get('total_events', 0),
                            'executionTimeMs': 0.0,
                            'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                        })
                        continue

                    # Phase 4: Multi-Session Concurrency & Transactions (TCL)
                    if test_kind in ('transaction', 'concurrency', 'tcl') or tc.get('steps'):
                        res = evaluate_transaction_test_case(runner=runner, tc=tc, schema_name=runner.schema_name)
                        tc_score = round(weight * res['score_factor'], 2)
                        earned_weight += tc_score
                        test_results.append({
                            'name': test_name,
                            'kind': test_kind,
                            'weight': weight,
                            'score': tc_score,
                            'passed': res['passed'],
                            'reason': res['reason'],
                            'actualRowCount': 1 if res['passed'] else 0,
                            'expectedRowCount': 1,
                            'executionTimeMs': 0.0,
                            'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                        })
                        continue

                    # Phase 4: Roles, Permissions & RLS (DCL)
                    if test_kind in ('dcl', 'permission', 'rls', 'role') or tc.get('allowedStatements') or tc.get('prohibitedStatements'):
                        res = evaluate_dcl_test_case(runner=runner, tc=tc, schema_name=runner.schema_name)
                        tc_score = round(weight * res['score_factor'], 2)
                        earned_weight += tc_score
                        test_results.append({
                            'name': test_name,
                            'kind': test_kind,
                            'weight': weight,
                            'score': tc_score,
                            'passed': res['passed'],
                            'reason': res['reason'],
                            'actualRowCount': res.get('passed_checks', 0),
                            'expectedRowCount': res.get('total_checks', 0),
                            'executionTimeMs': 0.0,
                            'mismatchDetails': res.get('details') if test_kind == 'visible' else None
                        })
                        continue

                    ref_exec_err = None
                    try:
                        actual_rows, actual_cols, actual_overflow, actual_time = runner.execute_query(
                            sql_query=ref_query,
                            max_rows=max_rows,
                            is_student=False
                        )
                    except Exception as rq_err:
                        ref_exec_err = rq_err
                        actual_rows, actual_cols, actual_overflow, actual_time = [], [], False, 0.0
                    ref_script = manifest.get('referenceScript') or manifest.get('referenceSql') or manifest.get('referenceDdl') or tc.get('referenceScript')
                    if ref_script:
                        try:
                            with SandboxedSqlRunner(job_id=f"{job_id}_ref_{idx}") as ref_runner:
                                ref_runner.load_fixture(full_setup)
                                ref_runner.execute_script(ref_script)
                                expected_rows, expected_cols, ref_overflow, ref_time = ref_runner.execute_query(
                                    sql_query=ref_query,
                                    max_rows=max_rows,
                                    is_student=False
                                )
                        except Exception as ref_err:
                            logger.warning(f"Failed to execute reference script for test '{test_name}': {ref_err}")
                            expected_rows = tc.get('expectedRows')
                            expected_cols = tc.get('expectedColumns')
                    else:
                        expected_rows = tc.get('expectedRows')
                        expected_cols = tc.get('expectedColumns')

                    is_catalog_query = any(k in (ref_query or '').lower() for k in ['information_schema', 'pg_catalog', 'pg_indexes', 'pg_views', 'pg_tables', 'current_schema()'])
                    if expected_rows is None:
                        if is_catalog_query:
                            if len(actual_rows) > 0:
                                expected_rows = actual_rows
                                expected_cols = actual_cols
                            else:
                                expected_rows = [['<expected_schema_objects_not_found>']]
                                expected_cols = actual_cols or ['status']
                        elif ref_exec_err is not None:
                            expected_rows = []
                            expected_cols = []
                        else:
                            expected_rows = None
                            expected_cols = None

                    if not is_catalog_query and expected_rows is None:
                        comp_res = {
                            'passed': False,
                            'score_factor': 0.0,
                            'reason': 'Evaluation configuration error: assignment manifest is missing referenceScript or expectedRows.',
                            'actual_count': len(actual_rows),
                            'expected_count': 0,
                            'mismatch_details': {'error': 'EVALUATION_CONFIGURATION_ERROR'}
                        }
                    else:
                        from schema_differ import split_sql_statements
                        stmts = split_sql_statements(student_sql)
                        cand_queries = [s.strip() for s in stmts if re.match(r'^\s*(SELECT|WITH)\b', s, re.I)]
                        if not cand_queries:
                            cand_queries = [student_sql.strip()]

                        # Compute expected rows on clean full_setup using the same runner BEFORE any student scratchpad
                        if tc.get('expectedRows') is not None:
                            expected_rows = tc.get('expectedRows')
                            expected_cols = tc.get('expectedColumns')
                        else:
                            try:
                                expected_rows, expected_cols, ref_overflow, ref_time = runner.execute_query(
                                    sql_query=ref_query,
                                    max_rows=max_rows,
                                    is_student=False
                                )
                            except Exception as ref_err:
                                logger.warning(f"Error executing reference query: {ref_err}")
                                expected_rows = tc.get('expectedRows') or []
                                expected_cols = tc.get('expectedColumns') or []

                        scratchpad = [s for s in stmts if not re.match(r'^\s*(SELECT|WITH)\b', s, re.I)]
                        scratchpad_loaded = False
                        if scratchpad and not full_setup.strip():
                            try:
                                runner.execute_script("\n".join(scratchpad))
                                scratchpad_loaded = True
                            except Exception as setup_err:
                                logger.warning(f"Could not preload student setup DDL/DML: {setup_err}")

                        allow_extra_cols = tc.get('allowExtraColumns', manifest.get('allowExtraColumns'))
                        proj_policy = tc.get('projectionPolicy', manifest.get('projectionPolicy', 'flexible'))
                        extra_col_pen = tc.get('extraColumnPenalty', manifest.get('extraColumnPenalty', 0.15))

                        comp_res, actual_rows, actual_cols, actual_time, actual_overflow, _ = _evaluate_candidates(
                            runner=runner,
                            cand_queries=cand_queries,
                            ref_query=ref_query,
                            expected_rows=expected_rows,
                            expected_cols=expected_cols,
                            enforce_order=enforce_order,
                            enforce_col_names=enforce_col_names,
                            max_rows=max_rows,
                            question_tag=tc.get('questionId') or f"Q{idx + 1}",
                            allow_extra_columns=allow_extra_cols,
                            projection_policy=proj_policy,
                            extra_column_penalty=extra_col_pen
                        )

                        err_text = str((comp_res.get('mismatch_details') or {}).get('error', '')).lower()
                        if (
                            not comp_res['passed']
                            and scratchpad
                            and not scratchpad_loaded
                            and ('does not exist' in err_text or 'undefined' in err_text)
                        ):
                            try:
                                runner.execute_script("\n".join(scratchpad))
                                scratchpad_loaded = True
                                try:
                                    explicit_sm = manifest.get('schemaMapping')
                                    if isinstance(explicit_sm, dict) and inferred_col_mapping:
                                        merged_cols = {**inferred_col_mapping.get('columns', {}), **(explicit_sm.get('columns') or {})}
                                        schema_mapping = {**explicit_sm, 'columns': merged_cols}
                                    else:
                                        schema_mapping = explicit_sm or inferred_col_mapping or None
                                    rewritten_ref = rewrite_query_with_schema_mapping(ref_query, schema_mapping)
                                    expected_rows, expected_cols, _, _ = runner.execute_query(
                                        sql_query=rewritten_ref,
                                        max_rows=max_rows,
                                        is_student=False
                                    )
                                except Exception as ref_custom_err:
                                    logger.info(f"Notice executing reference query on student dataset: {ref_custom_err}")

                                comp_res, actual_rows, actual_cols, actual_time, actual_overflow, _ = _evaluate_candidates(
                                    runner=runner,
                                    cand_queries=cand_queries,
                                    ref_query=ref_query,
                                    expected_rows=expected_rows,
                                    expected_cols=expected_cols,
                                    enforce_order=enforce_order,
                                    enforce_col_names=enforce_col_names,
                                    max_rows=max_rows,
                                    question_tag=tc.get('questionId') or f"Q{idx + 1}",
                                    allow_extra_columns=allow_extra_cols,
                                    projection_policy=proj_policy,
                                    extra_column_penalty=extra_col_pen
                                )
                            except Exception as setup_err:
                                logger.warning(f"Could not lazy-load student setup DDL/DML: {setup_err}")

                    total_exec_time += actual_time

                    is_ddl_smoke_check = (
                        tc.get('validationType') == 'schema_ddl'
                        or bool(re.match(r'^SELECT\s+1(?:\s+AS\s+[a-zA-Z_][a-zA-Z0-9_]*)?$', ref_query.strip().rstrip(';'), re.I))
                    )
                    is_state_check = (
                        tc.get('assertionType') == 'database_state'
                        or tc.get('validationType') == 'db_state'
                        or any(kw in test_name.lower() for kw in ('data insertion', 'dml record', 'table record', 'database state', 'seed record'))
                    )
                    if mode == 'script':
                        if not is_catalog_query and not is_ddl_smoke_check and not is_state_check and cand_queries:
                            comp_res, actual_rows, actual_cols, cand_time, actual_overflow, _ = _evaluate_candidates(
                                runner=runner,
                                cand_queries=cand_queries,
                                ref_query=ref_query,
                                expected_rows=expected_rows or [],
                                expected_cols=expected_cols or [],
                                enforce_order=enforce_order,
                                enforce_col_names=enforce_col_names,
                                max_rows=max_rows,
                                allow_extra_columns=allow_extra_cols,
                                projection_policy=proj_policy,
                                extra_column_penalty=extra_col_pen
                            )
                            total_exec_time += cand_time
                        elif ref_exec_err is not None:
                            comp_res = {
                                'passed': False,
                                'score_factor': 0.0,
                                'reason': f"Reference check failed on student schema: {ref_exec_err}",
                                'actual_count': 0,
                                'expected_count': len(expected_rows or []),
                                'mismatch_details': {'error': str(ref_exec_err)}
                            }
                        else:
                            comp_res = compare_query_results(
                                actual_rows=actual_rows,
                                expected_rows=expected_rows,
                                actual_columns=actual_cols,
                                expected_columns=expected_cols,
                                enforce_order=enforce_order,
                                enforce_column_names=enforce_col_names,
                                allow_extra_columns=allow_extra_cols,
                                projection_policy=proj_policy,
                                extra_column_penalty=extra_col_pen,
                                max_allowed_rows=max_rows,
                                has_overflow=actual_overflow
                            )

                    score_factor = comp_res['score_factor']
                    if comp_res['passed'] and hasattr(runner, 'repairs_applied') and runner.repairs_applied:
                        matched_rep = None
                        for rep in runner.repairs_applied:
                            t_name = rep.get('table_name')
                            if t_name and (t_name in ref_query.lower() or t_name in test_name.lower()):
                                matched_rep = rep
                                break

                        if matched_rep:
                            comp_res['reason'] += f" (Notice: Syntax issue on table '{matched_rep['table_name']}')."
                        else:
                            is_exec_tc = any(kw in test_name.lower() for kw in ['script execution', 'dependency ordering', 'execution', 'sequential', 'ordering'])
                            if is_exec_tc:
                                num_rep = len(runner.repairs_applied)
                                comp_res['reason'] += f" (Notice: Script had {num_rep} statement issue(s))."

                    tc_score = round(weight * score_factor, 2)
                    earned_weight += tc_score

                    test_results.append({
                        'test_id': test_id,
                        **({'criterion_id': tc.get('criterion_id')} if tc.get('criterion_id') else {}),
                        'name': test_name,
                        'kind': test_kind,
                        'weight': weight,
                        'score': tc_score,
                        'passed': comp_res['passed'],
                        'applicability': 'APPLICABLE',
                        'source': 'student',
                        'reason': comp_res['reason'],
                        'actualRowCount': comp_res['actual_count'],
                        'expectedRowCount': comp_res['expected_count'],
                        'executionTimeMs': actual_time,
                        'mismatchDetails': comp_res.get('mismatch_details') if test_kind == 'visible' else None
                    })
            except Exception as exec_err:
                logger.error(f"Execution error on test '{test_name}': {exec_err}")
                test_results.append({
                    'name': test_name,
                    'kind': test_kind,
                    'weight': weight,
                    'score': 0,
                    'passed': False,
                    'reason': f"Database execution error: {str(exec_err)}",
                    'actualRowCount': 0,
                    'expectedRowCount': 0,
                    'executionTimeMs': 0,
                    'mismatchDetails': {'error': 'EVALUATION_INFRA_ERROR'}
                })

    has_infra_or_config_error = any(
        isinstance(tr.get('mismatchDetails'), dict) and tr['mismatchDetails'].get('error') in ('EVALUATION_CONFIGURATION_ERROR', 'EVALUATION_INFRA_ERROR', 'EVALUATION_SECURITY_POLICY_ERROR')
        for tr in test_results
    ) and all(
        (isinstance(tr.get('mismatchDetails'), dict) and tr['mismatchDetails'].get('error') in ('EVALUATION_CONFIGURATION_ERROR', 'EVALUATION_INFRA_ERROR', 'EVALUATION_SECURITY_POLICY_ERROR')) or not tr.get('passed')
        for tr in test_results
    )

    # Calculate final normalized deterministic score (0 - 100), or None when config/infra blocks evaluation
    if has_infra_or_config_error and earned_weight == 0:
        final_score = None
        eval_status = 'EVALUATION_ERROR'
        err_cat = 'CONFIGURATION' if any(
            isinstance(tr.get('mismatchDetails'), dict) and tr['mismatchDetails'].get('error') == 'EVALUATION_CONFIGURATION_ERROR'
            for tr in test_results
        ) else 'INFRA'
    else:
        final_score = round((earned_weight / total_weight) * 100, 2) if total_weight > 0 else 0
        eval_status = 'SUCCESS' if final_score >= 100 else 'PARTIAL'
        err_cat = None

    # Build rubric breakdown
    rubric_breakdown = {}
    for tr in test_results:
        t_name = tr['name']
        rubric_breakdown[t_name] = round(rubric_breakdown.get(t_name, 0.0) + tr['score'], 2)

    return {
        'status': eval_status,
        'errorCategory': err_cat,
        'deterministicScore': final_score,
        'policyBlocked': False,
        'astAnalysis': ast_res,
        'testResults': test_results,
        'rubricBreakdown': rubric_breakdown,
        'executionMetrics': {
            'executionTimeMs': round(total_exec_time, 2),
            'testCount': len(test_results),
            'plan': plan
        },
        'rawStudentSql': raw_student_sql,
        'prunedStudentSql': pruned_sql_for_llm,
        'preparseDiagnostics': preparse_diagnostics,
        'normalizationNotices': normalization_notices,
        'scriptErrors': script_errors[:20],
        'error': None
    }


def main():
    """Reads input JSON from stdin, runs evaluation, writes JSON to stdout."""
    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            sys.stderr.write("sql_runner error: Empty stdin payload\n")
            sys.exit(1)

        payload = json.loads(raw_input)
        result = run_evaluation(payload)

        # Output JSON result to stdout
        sys.stdout.write(json.dumps(result))
        sys.stdout.flush()
        sys.exit(0)
    except Exception as err:
        sys.stderr.write(f"sql_runner fatal error: {str(err)}\n")
        sys.exit(1)


if __name__ == '__main__':
    main()
