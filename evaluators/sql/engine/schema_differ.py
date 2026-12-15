"""
schema_differ.py - AST & Catalog Schema Inspector with Typo Tolerance.
Extracts structural schema definitions (tables, columns, constraints, foreign keys),
computes fuzzy entity matching for student naming typos, and normalizes DDL scripts
so students receive fair partial credit instead of catastrophic 0s.
"""

import re
import difflib
import logging
from typing import Dict, Any, List, Tuple, Optional, Set

try:
    import sqlglot
    from sqlglot import exp
    from sqlglot.tokens import TokenType
    HAS_SQLGLOT = True
except ImportError:
    HAS_SQLGLOT = False

logger = logging.getLogger("schema_differ")


def extract_expected_tables(manifest: Dict[str, Any]) -> List[str]:
    """
    Extracts canonical table names required by the assignment manifest.
    Inspects manifest.expectedTables, manifest.tables, and test cases' reference queries.
    """
    expected: Set[str] = set()

    # 1. Explicit manifest declarations
    for key in ('expectedTables', 'tables', 'requiredTables'):
        val = manifest.get(key)
        if isinstance(val, list):
            for t in val:
                if isinstance(t, str) and t.strip():
                    expected.add(t.strip().lower().strip('"`'))

    # 2. Extract from testCases queries
    test_cases = manifest.get('testCases', [])
    if isinstance(manifest, list):
        test_cases = manifest

    all_queries = [manifest.get('referenceQuery', '')]
    for tc in test_cases:
        if isinstance(tc, dict):
            q = tc.get('referenceQuery') or tc.get('query') or ''
            if q:
                all_queries.append(q)

    for q in all_queries:
        if not q:
            continue
        # Match table_name = 'xxx' or table_name = "xxx"
        for m in re.finditer(r"table_name\s*=\s*['\"]([a-zA-Z0-9_]+)['\"]", q, re.I):
            expected.add(m.group(1).lower())
        # Match table_name IN ('xxx', 'yyy')
        in_match = re.search(r"table_name\s+IN\s*\(\s*([^)]+)\)", q, re.I)
        if in_match:
            raw_items = in_match.group(1)
            for item in re.findall(r"['\"]([a-zA-Z0-9_]+)['\"]", raw_items):
                expected.add(item.lower())
        # Match tc.table_name = 'xxx'
        for m in re.finditer(r"\btable_name\s*=\s*['\"]([a-zA-Z0-9_]+)['\"]", q, re.I):
            expected.add(m.group(1).lower())
        # Match FROM / JOIN table references in SELECT reference queries (skip catalog schemas)
        for m in re.finditer(r"\b(?:FROM|JOIN)\s+(?:([a-zA-Z0-9_\"]+)\.)?[\"`]?([a-zA-Z_][a-zA-Z0-9_]*)[\"`]?", q, re.I):
            schema_prefix = (m.group(1) or '').lower().strip('"')
            tbl = m.group(2).lower()
            if schema_prefix in ('information_schema', 'pg_catalog'):
                continue
            if tbl not in ('information_schema', 'pg_catalog', 'pg_indexes', 'pg_views', 'pg_tables', 'dual'):
                expected.add(tbl)

    # 3. Extract from setupSql / schema / referenceScript CREATE TABLE statements
    for key in ('setupSql', 'schema', 'referenceScript', 'referenceSql', 'referenceDdl'):
        sql_blk = manifest.get(key)
        if isinstance(sql_blk, str) and sql_blk.strip():
            for t in extract_created_tables(sql_blk):
                expected.add(t)

    return sorted(list(expected))


def extract_created_tables(sql_text: str) -> List[str]:
    """
    Extracts table names created by CREATE TABLE statements in the SQL text.
    Handles optional IF NOT EXISTS, schema qualifiers, and quotes.
    """
    created: List[str] = []
    # Pattern matching CREATE TABLE [IF NOT EXISTS] [schema.]name
    pattern = re.compile(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[a-zA-Z0-9_]+\.)?[\"`]?([a-zA-Z0-9_]+)[\"`]?",
        re.I
    )
    for match in pattern.finditer(sql_text):
        tbl = match.group(1).lower()
        if tbl not in created:
            created.append(tbl)
    return created


def compute_name_similarity(name1: str, name2: str) -> float:
    """
    Computes fuzzy similarity ratio between two table or column identifiers.
    Applies aggressive normalization for common student naming habits:
      - Trailing run numbers (e.g. users3 -> users)
      - Table prefixes (e.g. tbl_users -> users)
      - Singular/plural forms (e.g. user -> users)
    """
    n1 = name1.lower().strip('"`')
    n2 = name2.lower().strip('"`')

    if n1 == n2:
        return 1.0

    # Strip trailing digits or underscores (students re-running in pgAdmin append 1, 2, 3...)
    base1 = re.sub(r'[\d_]+$', '', n1)
    base2 = re.sub(r'[\d_]+$', '', n2)
    if base1 and base1 == base2:
        return 0.95

    # Strip tbl_ or tb_ prefixes
    p1 = re.sub(r'^(?:tbl_|tb_|table_)', '', n1)
    p2 = re.sub(r'^(?:tbl_|tb_|table_)', '', n2)
    if p1 and p1 == p2:
        return 0.92

    # Singular / plural ending in 's'
    if n1 + 's' == n2 or n2 + 's' == n1:
        return 0.90

    # Domain-prefix variants (e.g. college_students <-> students, school_students <-> students)
    if len(n1) >= 4 and len(n2) >= 4 and (n1.endswith('_' + n2) or n2.endswith('_' + n1)):
        return 0.85

    # General Levenshtein ratio
    return difflib.SequenceMatcher(None, n1, n2).ratio()


def find_table_name_mappings(
    created_tables: List[str],
    expected_tables: List[str],
    threshold: float = 0.75
) -> Dict[str, Tuple[str, float]]:
    """
    Maps student created tables to canonical expected tables if similarity >= threshold.
    Returns: { student_table_name: (canonical_table_name, similarity_score) }
    """
    mappings: Dict[str, Tuple[str, float]] = {}

    for created in created_tables:
        if created in expected_tables:
            continue  # Exact match, no mapping needed

        best_match = None
        best_score = 0.0

        for expected in expected_tables:
            score = compute_name_similarity(created, expected)
            if score > best_score:
                best_score = score
                best_match = expected

        if best_match and best_score >= threshold:
            mappings[created] = (best_match, round(best_score, 2))

    return mappings


def _type_family(sql_type: str) -> str:
    t = (sql_type or '').split('(')[0].strip().upper()
    if t in ('DECIMAL', 'NUMERIC', 'FLOAT', 'FLOAT4', 'FLOAT8', 'DOUBLE', 'REAL', 'MONEY'):
        return 'FLOAT'
    if t in ('INT', 'INTEGER', 'INT2', 'INT4', 'INT8', 'BIGINT', 'SMALLINT', 'TINYINT', 'SERIAL', 'BIGSERIAL'):
        return 'INT'
    if t in ('VARCHAR', 'CHAR', 'TEXT', 'CHARACTER', 'NVARCHAR', 'VARYING', 'UUID'):
        return 'TEXT'
    if t in ('DATE', 'TIME', 'TIMESTAMP', 'TIMESTAMPTZ', 'INTERVAL'):
        return 'DATE'
    if t in ('BOOL', 'BOOLEAN'):
        return 'BOOL'
    return t


def _extract_table_structures(sql_text: str) -> Dict[str, Dict[str, Any]]:
    """Extracts structural signatures (col count, PK/FK flags, type families, columns) per CREATE TABLE."""
    if not sql_text or not sql_text.strip() or not HAS_SQLGLOT:
        return {}
    structures: Dict[str, Dict[str, Any]] = {}
    for raw_stmt in split_sql_statements(sql_text):
        if not re.search(r'\bCREATE\s+TABLE\b', raw_stmt, re.I):
            continue
        try:
            stmt = sqlglot.parse_one(raw_stmt, read='postgres')
        except Exception:
            continue
        if not isinstance(stmt, exp.Create) or str(stmt.args.get('kind', '')).upper() != 'TABLE':
            continue
        tbl_expr = stmt.this
        if isinstance(tbl_expr, exp.Schema) and isinstance(tbl_expr.this, exp.Table):
            tbl_name = tbl_expr.this.name.lower()
            cols = [e for e in tbl_expr.expressions if isinstance(e, exp.ColumnDef)]
            has_pk = any(isinstance(e, exp.PrimaryKey) for e in tbl_expr.expressions) or any(
                c.find(exp.PrimaryKeyColumnConstraint) is not None for c in cols
            )
            has_fk = any(isinstance(e, exp.ForeignKey) for e in tbl_expr.expressions) or any(
                c.find(exp.Reference) is not None for c in cols
            )
            col_pairs = [
                (c.name.lower(), str(c.args.get('kind', '')).split('(')[0].upper())
                for c in cols if c.name
            ]
            types = sorted(t for _, t in col_pairs if t)
            structures[tbl_name] = {
                'col_count': len(cols),
                'has_pk': has_pk,
                'has_fk': has_fk,
                'types': types,
                'columns': col_pairs,
            }
    return structures


_COL_SEMANTIC_GROUPS = (
    {'cost', 'price', 'amount', 'fee', 'salary', 'rate', 'total', 'revenue', 'budget', 'wholesale'},
    {'qty', 'quantity', 'count', 'stock', 'units', 'num'},
    {'name', 'title', 'label'},
    {'category', 'type', 'group', 'department', 'dept'},
    {'city', 'location', 'address', 'region', 'place'},
)


def _col_semantic_match(a: str, b: str) -> bool:
    ta = set(re.split(r'[_\s]+', a.lower()))
    tb = set(re.split(r'[_\s]+', b.lower()))
    if ta & tb:
        return True
    return any((ta & grp) and (tb & grp) for grp in _COL_SEMANTIC_GROUPS)


def infer_column_mapping(student_sql: str, ref_sql: str) -> Dict[str, Any]:
    """Unambiguously maps reference column names to student column names for matched tables."""
    if not student_sql or not ref_sql:
        return {}
    stu_structs = _extract_table_structures(student_sql)
    ref_structs = _extract_table_structures(ref_sql)
    if not stu_structs or not ref_structs:
        return {}

    col_maps: Dict[str, Dict[str, str]] = {}
    for ref_tbl, ref_info in ref_structs.items():
        if ref_tbl not in stu_structs:
            continue
        ref_cols = ref_info.get('columns', [])
        stu_cols = stu_structs[ref_tbl].get('columns', [])
        stu_names = {c for c, _ in stu_cols}
        used_stu = {c for c, _ in ref_cols if c in stu_names}
        tbl_map: Dict[str, str] = {}

        for rc_name, rc_type in ref_cols:
            if rc_name in stu_names:
                continue
            rc_fam = _type_family(rc_type)
            avail = [(sc, st) for sc, st in stu_cols if sc not in used_stu]
            cands = [(sc, st) for sc, st in avail if _type_family(st) == rc_fam]
            if not cands and rc_fam in ('FLOAT', 'INT'):
                cands = [(sc, st) for sc, st in avail if _type_family(st) in ('FLOAT', 'INT')]
            if len(cands) == 1:
                chosen = cands[0][0]
            elif len(cands) > 1:
                sem = [sc for sc, _ in cands if _col_semantic_match(rc_name, sc)]
                if len(sem) == 1:
                    chosen = sem[0]
                else:
                    sims = [(compute_name_similarity(rc_name, sc), sc) for sc, _ in cands]
                    sims.sort(reverse=True)
                    chosen = sims[0][1] if (sims[0][0] >= 0.6 and sims[0][0] > sims[1][0]) else None
            else:
                chosen = None
            if chosen:
                tbl_map[rc_name] = chosen
                used_stu.add(chosen)

        if tbl_map:
            col_maps[ref_tbl] = tbl_map

    return {'columns': col_maps} if col_maps else {}


def _find_structural_table_mappings(
    student_sql: str,
    ref_sql: str,
    unmapped_student: List[str],
    unmapped_expected: List[str],
) -> Dict[str, Tuple[str, float]]:
    """Unambiguous structural mapping for creative table names (matches PK/FK semantics & column types)."""
    if not unmapped_student or not unmapped_expected or not ref_sql:
        return {}
    s_structs = _extract_table_structures(student_sql)
    r_structs = _extract_table_structures(ref_sql)
    mappings: Dict[str, Tuple[str, float]] = {}
    used_expected: Set[str] = set()

    for s_tbl in unmapped_student:
        s_info = s_structs.get(s_tbl.lower())
        if not s_info or s_info['col_count'] == 0:
            continue
        candidates: List[Tuple[str, float]] = []
        for e_tbl in unmapped_expected:
            if e_tbl in used_expected:
                continue
            e_info = r_structs.get(e_tbl.lower())
            if not e_info or e_info['col_count'] == 0:
                continue
            # Preserve PK/FK roles when disambiguating multiple tables
            if (len(unmapped_expected) > 1 or len(unmapped_student) > 1) and (s_info['has_pk'] != e_info['has_pk'] or s_info['has_fk'] != e_info['has_fk']):
                continue
            if abs(s_info['col_count'] - e_info['col_count']) > 2:
                continue
            s_set = {_type_family(t) for t in s_info['types']}
            e_set = {_type_family(t) for t in e_info['types']}
            type_overlap = len(s_set & e_set) / max(1, len(e_set))
            if type_overlap >= 0.65:
                score = round(0.8 + 0.2 * type_overlap - 0.03 * abs(s_info['col_count'] - e_info['col_count']), 2)
                candidates.append((e_tbl, score))

        candidates.sort(key=lambda x: x[1], reverse=True)
        # Only accept if strictly unambiguous (single candidate or clear top score)
        if len(candidates) == 1 or (len(candidates) > 1 and candidates[0][1] - candidates[1][1] >= 0.05):
            best_tbl, best_score = candidates[0]
            mappings[s_tbl] = (best_tbl, best_score)
            used_expected.add(best_tbl)
    return mappings


def normalize_student_ddl(
    sql_text: str,
    manifest: Dict[str, Any]
) -> Tuple[str, Dict[str, str], List[str]]:
    """
    Detects table name typos and harmonizes student DDL script to canonical expected names.
    Returns:
        (normalized_sql, table_alias_map, list_of_applied_notices)
    """
    expected_tables = extract_expected_tables(manifest)
    if not expected_tables:
        return sql_text, {}, []

    created_tables = extract_created_tables(sql_text)
    mappings = find_table_name_mappings(created_tables, expected_tables)

    unmapped_student = [t for t in created_tables if t not in mappings and t not in expected_tables]
    unmapped_expected = [t for t in expected_tables if t not in created_tables and t not in {v[0] for v in mappings.values()}]
    ref_sql = '\n'.join(
        p for p in [
            manifest.get('setupSql'),
            manifest.get('schema'),
            manifest.get('referenceScript'),
            manifest.get('referenceSql'),
            manifest.get('referenceDdl'),
        ] if isinstance(p, str) and p.strip()
    )
    if unmapped_student and unmapped_expected and ref_sql:
        struct_maps = _find_structural_table_mappings(sql_text, ref_sql, unmapped_student, unmapped_expected)
        mappings.update(struct_maps)

    if not mappings:
        return sql_text, {}, []

    normalized_sql = sql_text
    applied_notices: List[str] = []
    alias_map: Dict[str, Dict[str, Any]] = {}

    for student_name, (canonical_name, score) in mappings.items():
        info = {
            'original': student_name,
            'canonical': canonical_name,
            'score': score
        }
        alias_map[student_name] = info
        alias_map[canonical_name] = info

        notice = (
            f"Table '{student_name}' was automatically mapped to required '{canonical_name}' "
            f"(similarity {int(score * 100)}%)."
        )
        applied_notices.append(notice)
        logger.info(f"[SchemaDiffer] {notice}")

        # Replace table occurrences cleanly respecting boundaries or quotes
        # 1. Quoted instances: "orders3" -> "orders"
        normalized_sql = re.sub(
            rf'["`]{re.escape(student_name)}["`]',
            f'"{canonical_name}"',
            normalized_sql,
            flags=re.I
        )
        # 2. Unquoted word-boundary instances: orders3 -> orders
        normalized_sql = re.sub(
            rf'\b{re.escape(student_name)}\b',
            canonical_name,
            normalized_sql,
            flags=re.I
        )

    return normalized_sql, alias_map, applied_notices


def rewrite_query_with_schema_mapping(
    query: str,
    schema_mapping: Optional[Dict[str, Any]] = None,
    created_tables: Optional[List[str]] = None
) -> str:
    """
    Scope-aware AST query rewriter for student custom schemas.
    Re-maps physical tables and columns using AST traversal (sqlglot) while strictly
    preserving table aliases, CTE scopes, correlated subqueries, comments, and string literals.
    """
    if not query or not query.strip():
        return query

    table_map: Dict[str, str] = {}
    col_map: Dict[str, str] = {}
    qualified_col_map: Dict[Tuple[str, str], str] = {}

    if schema_mapping:
        # Extract tables
        raw_tables = schema_mapping.get('tables', {})
        if isinstance(raw_tables, dict):
            for k, v in raw_tables.items():
                if isinstance(k, str) and isinstance(v, str):
                    table_map[k.strip().lower()] = v.strip().lower()

        # Extract columns
        raw_cols = schema_mapping.get('columns', {})
        if isinstance(raw_cols, dict):
            for k, v in raw_cols.items():
                if isinstance(v, dict):
                    # Table-scoped columns: {"employees": {"employee_id": "id"}}
                    tbl = k.strip().lower()
                    for c_orig, c_new in v.items():
                        if isinstance(c_orig, str) and isinstance(c_new, str):
                            qualified_col_map[(tbl, c_orig.strip().lower())] = c_new.strip().lower()
                            col_map[c_orig.strip().lower()] = c_new.strip().lower()
                elif isinstance(k, str) and isinstance(v, str):
                    col_map[k.strip().lower()] = v.strip().lower()

    # Fallback table inference if not in explicit map
    if created_tables:
        for ct in created_tables:
            ct_lower = ct.lower()
            if ct_lower not in table_map.values():
                for m in re.finditer(r'\b(?:FROM|JOIN)\s+([a-zA-Z0-9_]+)\b', query, re.I):
                    ref_tbl = m.group(1).lower()
                    if ref_tbl not in table_map and ref_tbl != ct_lower:
                        if compute_name_similarity(ref_tbl, ct_lower) >= 0.7 or len(created_tables) == 1:
                            table_map[ref_tbl] = ct_lower

    if not table_map and not col_map and not qualified_col_map:
        return query

    # Preferred AST Path via sqlglot: Scope-aware, protects literals and aliases
    if HAS_SQLGLOT:
        try:
            tree = sqlglot.parse_one(query, read='postgres')

            # 1. Collect CTE names: table references matching CTE names must NOT be rewritten
            cte_names = set()
            for cte in tree.find_all(exp.CTE):
                if cte.alias:
                    cte_names.add(cte.alias.lower())

            # 2. Map table references
            for t in tree.find_all(exp.Table):
                t_name = (t.name or '').lower()
                if t_name in cte_names:
                    continue
                if t_name in table_map:
                    t.set('this', exp.to_identifier(table_map[t_name]))

            # 3. Map column references
            for c in tree.find_all(exp.Column):
                c_name = (c.name or '').lower()
                c_tbl = (c.table or '').lower()

                if c_tbl and (c_tbl, c_name) in qualified_col_map:
                    new_tbl = table_map.get(c_tbl, c_tbl)
                    c.set('table', exp.to_identifier(new_tbl))
                    c.set('this', exp.to_identifier(qualified_col_map[(c_tbl, c_name)]))
                elif c_tbl and c_tbl in table_map:
                    new_tbl = table_map[c_tbl]
                    c.set('table', exp.to_identifier(new_tbl))
                    if c_name in col_map:
                        c.set('this', exp.to_identifier(col_map[c_name]))
                elif c_name in col_map:
                    c.set('this', exp.to_identifier(col_map[c_name]))

            return tree.sql(dialect='postgres')
        except Exception as ast_err:
            logger.debug(f"AST schema rewriting fallback to regex: {ast_err}")

    # Fallback regex path
    rewritten = query
    for (tbl, orig_col), new_col in qualified_col_map.items():
        new_tbl = table_map.get(tbl, tbl)
        pattern = rf'\b{re.escape(tbl)}\.{re.escape(orig_col)}\b'
        rewritten = re.sub(pattern, f"{new_tbl}.{new_col}", rewritten, flags=re.I)

    for orig_tbl, new_tbl in table_map.items():
        for orig_col, new_col in col_map.items():
            pattern = rf'\b{re.escape(orig_tbl)}\.{re.escape(orig_col)}\b'
            rewritten = re.sub(pattern, f"{new_tbl}.{new_col}", rewritten, flags=re.I)

    for orig_col, new_col in col_map.items():
        if orig_col != new_col:
            pattern = rf'\b{re.escape(orig_col)}\b'
            rewritten = re.sub(pattern, new_col, rewritten, flags=re.I)

    for orig_tbl, new_tbl in table_map.items():
        if orig_tbl != new_tbl:
            pattern = rf'\b{re.escape(orig_tbl)}\b'
            rewritten = re.sub(pattern, new_tbl, rewritten, flags=re.I)

    return rewritten


def split_sql_statements(sql_text: str) -> List[str]:
    """
    Splits multi-statement SQL script into individual executable statements.
    Uses sqlglot's PostgreSQL tokenizer when available (preserving exact source
    substrings, dollar-quoted blocks, quoted identifiers, and strings), falling back
    to the character-level lexer if tokenization fails.
    """
    if HAS_SQLGLOT and sql_text:
        try:
            tokens = sqlglot.tokenize(sql_text, read="postgres")
            stmts: List[str] = []
            stmt_start = 0
            for tok in tokens:
                if tok.token_type == TokenType.SEMICOLON:
                    stmt = sql_text[stmt_start:tok.start].strip()
                    if stmt:
                        stmts.append(stmt)
                    stmt_start = tok.end + 1
            last_stmt = sql_text[stmt_start:].strip()
            if last_stmt:
                if len(last_stmt) <= 3 and not re.search(r'\b(SET|USE|DO)\b', last_stmt, re.I):
                    pass
                else:
                    stmts.append(last_stmt)
            return stmts
        except Exception:
            pass

    statements = []
    current: List[str] = []
    in_single_quote = False
    in_double_quote = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: Optional[str] = None
    i = 0
    length = len(sql_text)

    while i < length:
        ch = sql_text[i]
        next_ch = sql_text[i + 1] if i + 1 < length else ''

        # Inside dollar-quoted block ($tag$...$tag$)
        if dollar_tag is not None:
            if sql_text.startswith(dollar_tag, i):
                current.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            current.append(ch)
            i += 1
            continue

        # Handle comments
        if not in_single_quote and not in_double_quote:
            if not in_line_comment and not in_block_comment:
                if ch == '-' and next_ch == '-':
                    in_line_comment = True
                    current.append('--')
                    i += 2
                    continue
                elif ch == '/' and next_ch == '*':
                    in_block_comment = True
                    current.append('/*')
                    i += 2
                    continue
                elif ch == '$':
                    tag_m = re.match(r'\$(?:[a-zA-Z_][a-zA-Z0-9_]*)?\$', sql_text[i:])
                    if tag_m:
                        dollar_tag = tag_m.group(0)
                        current.append(dollar_tag)
                        i += len(dollar_tag)
                        continue
            elif in_line_comment:
                current.append(ch)
                if ch == '\n':
                    in_line_comment = False
                i += 1
                continue
            elif in_block_comment:
                current.append(ch)
                if ch == '*' and next_ch == '/':
                    current.append('/')
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue

        # Handle string literals & backslash escapes inside strings (e.g. E'don\'t')
        if not in_line_comment and not in_block_comment:
            if in_single_quote and ch == '\\' and next_ch:
                current.append(ch)
                current.append(next_ch)
                i += 2
                continue
            if ch == "'" and not in_double_quote:
                in_single_quote = not in_single_quote
            elif ch == '"' and not in_single_quote:
                in_double_quote = not in_double_quote
            elif ch == ';' and not in_single_quote and not in_double_quote:
                stmt = "".join(current).strip()
                if stmt:
                    statements.append(stmt)
                current = []
                i += 1
                continue

        current.append(ch)
        i += 1

    # Remaining statement without trailing semicolon
    last_stmt = "".join(current).strip()
    if last_stmt:
        # Ignore stray trailing single letters/symbols (e.g. ';v' or stray punctuation at end of file)
        if len(last_stmt) <= 3 and not re.search(r'\b(SET|USE|DO)\b', last_stmt, re.I):
            pass
        else:
            statements.append(last_stmt)

    return statements


GLOBAL_SQL_KEYWORDS = {
    # DML & Top-Level Data Queries
    'SELECT', 'WITH', 'INSERT', 'UPDATE', 'DELETE', 'MERGE', 'UPSERT', 'REPLACE',
    # DDL Statements
    'CREATE', 'ALTER', 'DROP', 'TRUNCATE', 'RENAME', 'COMMENT',
    # DCL & Administrative Operations
    'GRANT', 'REVOKE', 'SET', 'SHOW', 'RESET', 'USE', 'DESCRIBE', 'DESC',
    'EXPLAIN', 'ANALYZE', 'VACUUM', 'LOCK', 'UNLOCK', 'COPY', 'LOAD',
    # TCL & Procedural Flow
    'BEGIN', 'START', 'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'DO', 'CALL', 'EXEC',
    'EXECUTE', 'DECLARE', 'PREPARE', 'DEALLOCATE', 'OPEN', 'CLOSE', 'FETCH',
    # Query Clauses & Structure
    'FROM', 'WHERE', 'GROUP', 'BY', 'HAVING', 'ORDER', 'LIMIT', 'OFFSET',
    'TOP', 'SAMPLE', 'QUALIFY', 'WINDOW', 'OVER', 'PARTITION', 'FILTER',
    'FIRST', 'NEXT', 'ROWS', 'ROW', 'ONLY', 'TIES',
    # Joins & Relations
    'JOIN', 'INNER', 'LEFT', 'RIGHT', 'FULL', 'OUTER', 'CROSS', 'NATURAL', 'LATERAL',
    'ON', 'USING', 'APPLY',
    # Set Operations
    'UNION', 'INTERSECT', 'EXCEPT', 'MINUS', 'ALL', 'DISTINCT',
    # Values, Output & Returning
    'VALUES', 'VALUE', 'DEFAULT', 'RETURNING', 'OUTPUT',
    # Conditionals & Logic
    'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'IF', 'ELSIF',
    'AND', 'OR', 'NOT', 'IN', 'IS', 'NULL', 'BETWEEN', 'LIKE', 'ILIKE', 'SIMILAR',
    'EXISTS', 'ANY', 'SOME', 'ALL', 'AS', 'ASC', 'DESC', 'NULLS',
    # Constraints, Keys & Table Schema Elements
    'CONSTRAINT', 'PRIMARY', 'FOREIGN', 'KEY', 'REFERENCES', 'CHECK', 'UNIQUE',
    'INDEX', 'CASCADE', 'RESTRICT', 'TRIGGER', 'PROCEDURE', 'FUNCTION', 'VIEW',
    'TABLE', 'DATABASE', 'SCHEMA', 'COLUMN', 'ADD', 'MODIFY', 'CHANGE'
}

# English conversational words and prepositions commonly found in student notes/prompts
ENGLISH_NOTE_INDICATORS = {
    'step', 'task', 'question', 'problem', 'part', 'ans', 'answer', 'note',
    'lab', 'assignment', 'exercise', 'scenario', 'requirement', 'instructions',
    'find', 'extract', 'retrieve', 'calculate', 'display', 'show', 'write',
    'skipping', 'highest', 'lowest', 'most', 'least', 'expensive', 'cheapest',
    'products', 'items', 'rows', 'output', 'solution', 'submission', 'completed',
    'my', 'your', 'here', 'the', 'please', 'verify', 'confirm', 'check'
}


def ensure_terminating_semicolons(sql_text: str) -> str:
    """
    Ensures multi-statement SQL has terminating semicolons between top-level statements
    (e.g. when students omit ';' after SELECT before CREATE INDEX).
    """
    if not sql_text or not sql_text.strip():
        return sql_text

    top_level_pattern = re.compile(
        r'^\s*(?:CREATE\s+(?:TABLE|INDEX|UNIQUE\s+INDEX|OR\s+REPLACE|VIEW|MATERIALIZED|SCHEMA|TRIGGER|FUNCTION|PROCEDURE)|ALTER\s+(?:TABLE|VIEW|SCHEMA)|DROP\s+(?:TABLE|INDEX|VIEW|SCHEMA)|INSERT\s+INTO|DELETE\s+FROM|TRUNCATE\s+TABLE|COPY\s+|EXPLAIN\b|SELECT\b|WITH\b|UPDATE\s+[a-zA-Z0-9_.]+\s+SET)',
        re.IGNORECASE
    )
    clause_continuation_pattern = re.compile(
        r'\b(UNION(?:\s+ALL)?|INTERSECT|EXCEPT|AND|OR|ON|WHERE|SET|FROM|JOIN)\s*$',
        re.IGNORECASE
    )

    lines = sql_text.splitlines()
    result = []
    prev_non_empty_idx = -1
    paren_depth = 0
    in_block_comment = False

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith('--'):
            result.append(line)
            continue

        if '/*' in stripped:
            in_block_comment = True
        if '*/' in stripped:
            in_block_comment = False
            result.append(line)
            continue

        if paren_depth == 0 and not in_block_comment and prev_non_empty_idx != -1 and top_level_pattern.match(stripped):
            prev_line = result[prev_non_empty_idx]
            prev_trimmed = prev_line.strip()
            is_with_cte_main_body = False
            if re.match(r'^(?:SELECT|INSERT|UPDATE|DELETE|VALUES)\b', stripped, re.I):
                stmt_lines = []
                for k in range(prev_non_empty_idx, -1, -1):
                    lk = result[k].strip()
                    if lk.endswith(';'):
                        break
                    stmt_lines.append(lk)
                stmt_text = "\n".join(reversed(stmt_lines))
                if re.match(r'^\s*WITH\b', stmt_text, re.I) and re.search(r'[),]\s*$', prev_trimmed):
                    is_with_cte_main_body = True
                elif re.match(r'^(?:SELECT|VALUES)\b', stripped, re.I) and (
                    re.match(r'^\s*INSERT\s+INTO\b', stmt_text, re.I)
                    or re.search(r'\bAS\s*$', prev_trimmed, re.I)
                ):
                    is_with_cte_main_body = True
            if not is_with_cte_main_body and not prev_trimmed.endswith(';') and not clause_continuation_pattern.search(prev_trimmed):
                result[prev_non_empty_idx] = prev_line + ';'

        for ch in stripped:
            if ch == '(':
                paren_depth += 1
            elif ch == ')':
                paren_depth = max(0, paren_depth - 1)

        prev_non_empty_idx = len(result)
        result.append(line)

    if prev_non_empty_idx != -1:
        last_line = result[prev_non_empty_idx]
        last_trimmed = last_line.strip()
        if not last_trimmed.endswith(';') and not last_trimmed.startswith('--'):
            result[prev_non_empty_idx] = last_line + ';'

    return "\n".join(result)


def sanitize_and_split_student_sql(raw_sql: str) -> Tuple[List[str], str, List[Dict[str, Any]]]:
    """
    Fault-tolerant pre-parser for student SQL submissions.
    1. Detects un-commented human notes/headings and auto-wraps them in '-- '
       while recording minor pedagogical diagnostic notes (-3 to -5 points).
       CRITICAL: Never comments out legitimate SQL clauses (e.g. ORDER BY, WHERE, FROM)
       written on separate lines!
    2. Cleans stray characters attached after semicolons (e.g. ';v' or ';x').
    3. Splits statements cleanly into individual executable statements.
    4. Returns (statements, sanitized_full_sql, diagnostic_notices).
    """
    if not raw_sql or not raw_sql.strip():
        return [], "", []

    lines = raw_sql.splitlines()
    sanitized_lines = []
    diagnostics = []

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            sanitized_lines.append(line)
            continue

        # Clean stray single character accidentally typed after semicolon (e.g. "LIMIT 2 OFFSET 3;v")
        stray_m = re.search(r';\s*([a-zA-Z0-9])$', stripped)
        if stray_m:
            stray_char = stray_m.group(1)
            stripped = re.sub(r';\s*[a-zA-Z0-9]$', ';', stripped)
            line = stripped
            diagnostics.append({
                'line': idx,
                'snippet': f";{stray_char}",
                'type': 'stray_trailing_char',
                'deduction': 0,
                'advice': f"Line {idx} had a stray character '{stray_char}' immediately after the semicolon. It was cleaned so the query executes properly."
            })

        # Already a comment or starts with valid SQL comment syntax
        if stripped.startswith('--') or stripped.startswith('/*') or stripped.startswith('*') or stripped.startswith('*/'):
            sanitized_lines.append(line)
            continue

        # Check the first token of the line
        first_token = re.split(r'[\s(\[,;]', stripped)[0].upper()

        # Determine if this line is an un-commented human explanatory note
        is_note = False

        # If the line starts with ANY recognized SQL statement or clause, it is SQL - NOT a note!
        if first_token not in GLOBAL_SQL_KEYWORDS:
            # 1. Matches explicit note prefixes (e.g. "Step 1:", "Question 2", "Lab 4:") or numbered prose ("1.They need...")
            if re.match(r'^(step|task|question|q\d+|problem|part|ans|answer|note|lab|assignment|query\s*[:\d]|exercise|scenario)\b', stripped, re.I):
                is_note = True
            elif re.match(r'^\d+\.\s*[A-Za-z]{2,}', stripped) and ';' not in stripped and not any(ch in stripped for ch in ('=', '<', '>', '(', ')')):
                is_note = True
            # 2. Ends with question mark or typical note colon (and is not a SQL statement)
            elif stripped.endswith('?') or (stripped.endswith(':') and not any(ch in stripped for ch in ('=', '<', '>', ';', '(', ')', '*', ',', '+', '-'))):
                is_note = True
            # 3. Contains clear conversational phrases (e.g. "here is my code", "solution for part 2")
            elif re.search(r'\b(my code|here is|solution for|completed by|submitted by|write a query|find the|extract the|get the|display the|retrieve the|verify that|check if|skipping the)\b', stripped, re.I):
                is_note = True
            # 4. Multi-word sentence containing common English conversational words without any SQL operators
            elif not any(char in stripped for char in ('=', '<', '>', ';', '(', ')', '*', ',', '+', '-', '/', '%', '.', '"', "'")):
                words = [w.lower() for w in re.findall(r'[a-zA-Z]+', stripped)]
                if len(words) >= 3 and any(w in ENGLISH_NOTE_INDICATORS for w in words):
                    is_note = True

        if is_note:
            sanitized_lines.append(f"-- [Auto-Commented Note] {line}")
            diagnostics.append({
                'line': idx,
                'snippet': stripped,
                'type': 'uncommented_note',
                'deduction': 0,
                'advice': f"Line {idx} ('{stripped}') appeared to be an explanatory note without '--' comment markers. It was auto-commented to allow your SQL to run cleanly."
            })
        else:
            sanitized_lines.append(line)

    sanitized_full_sql = ensure_terminating_semicolons("\n".join(sanitized_lines))
    stmts = split_sql_statements(sanitized_full_sql)
    filtered_stmts = [
        s for s in stmts
        if not re.match(r'^(?:\s*--[^\n]*\n|\s)*(?:BEGIN|COMMIT|END)(?:\s+TRANSACTION)?\s*;?\s*$', s, re.I)
    ]
    if len(filtered_stmts) != len(stmts):
        stmts = filtered_stmts
        sanitized_full_sql = "\n".join(s if s.rstrip().endswith(';') else f"{s};" for s in stmts)

    return stmts, sanitized_full_sql, diagnostics


def prune_bulk_inserts_for_llm(sql_text: str, max_chars: int = 12000, max_tuples: Optional[int] = None) -> str:
    """
    Keeps student SQL intact for LLM feedback without regex-corrupting VALUES
    containing parentheses or semicolons. Only trims at statement/line boundaries
    when the full script exceeds max_chars, or when max_tuples is explicitly set.
    """
    if not sql_text:
        return sql_text

    if max_tuples is not None:
        def _prune_insert(match: re.Match) -> str:
            header = match.group(1)
            values_body = match.group(2)
            tuples = re.findall(r'\([^)]*\)', values_body, re.DOTALL)
            if len(tuples) > max_tuples:
                kept_tuples = ",\n  ".join(tuples[:max_tuples])
                omitted_count = len(tuples) - max_tuples
                return (
                    f"{header}\n  {kept_tuples}\n"
                    f"  -- [SYSTEM NOTE: Student successfully provided and executed all {len(tuples)} rows in the database. "
                    f"The remaining {omitted_count} rows were collapsed by the system purely for display brevity];"
                )
            return match.group(0)
        pattern = re.compile(r'(\bINSERT\s+INTO\s+[^;]+?\bVALUES\s*)(.+?);', re.IGNORECASE | re.DOTALL)
        return pattern.sub(_prune_insert, sql_text)

    if len(sql_text) <= max_chars:
        return sql_text

    lines = sql_text.splitlines()
    kept: List[str] = []
    total = 0
    for line in lines:
        if total + len(line) + 1 > max_chars:
            kept.append("-- [SYSTEM NOTE: Remaining lines omitted for prompt brevity; full SQL executed in PostgreSQL.]")
            break
        kept.append(line)
        total += len(line) + 1
    return "\n".join(kept)

