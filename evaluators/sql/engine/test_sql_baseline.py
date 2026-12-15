"""
Phase 0 Golden Baseline Suite (evaluators/sql/engine/test_sql_baseline.py)
Captures reproducible pre-fix behavior of the SQL evaluator on real Modules 2-7 issues
so Phase 1-5 changes can be verified against concrete regressions.
"""

from ast_guard import validate_sql_ast
from schema_differ import ensure_terminating_semicolons, sanitize_and_split_student_sql
from sql_runner import check_ast_concept_match


KEERTHI_7MODULE_SQL = """
-- STEP 1: CREATE MASTER PARENT TABLE
CREATE TABLE corporate_stores (
    store_id INTEGER PRIMARY KEY,
    city_location VARCHAR(50)
);

-- STEP 2: CREATE DEPENDENT CHILD TABLE
CREATE TABLE checkout_registers (
    register_id INTEGER PRIMARY KEY,
    hardware_model VARCHAR(100),
    store_id INTEGER
);

-- STEP 3: CREATE ONE-TO-MANY RELATIONSHIP
ALTER TABLE checkout_registers
ADD CONSTRAINT fk_corporate_stores
FOREIGN KEY (store_id)
REFERENCES corporate_stores(store_id);

-- STEP 5: VERIFY THE FOREIGN KEY RELATIONSHIP
SELECT
    tc.constraint_name,
    tc.table_name,
    kcu.column_name,
    ccu.table_name AS referenced_table,
    ccu.column_name AS referenced_column
FROM information_schema.table_constraints AS tc
JOIN information_schema.key_column_usage AS kcu
    ON tc.constraint_name = kcu.constraint_name
    AND tc.constraint_schema = kcu.constraint_schema
JOIN information_schema.constraint_column_usage AS ccu
    ON ccu.constraint_name = tc.constraint_name
    AND ccu.constraint_schema = tc.constraint_schema
WHERE tc.constraint_type = 'FOREIGN KEY'
    AND tc.table_name = 'checkout_registers';
"""


def test_phase1_keerthi_ast_depth_fixed():
    """
    Phase 1 Fix Verification (Module 7 - KeerthiBhavani):
    Valid 3-table information_schema JOIN has shallow nesting depth (~6) and must pass
    validate_sql_ast without triggering AST_MAX_DEPTH_EXCEEDED.
    """
    res = validate_sql_ast(KEERTHI_7MODULE_SQL, mode="script")
    assert res["ast_error"] is None
    assert not any("AST_MAX_DEPTH_EXCEEDED" in err for err in res["forbidden_detected"])


def test_phase1_deeply_nested_subquery_still_blocked():
    """
    Phase 1 Guardrail: Genuine deep nesting (> MAX_AST_DEPTH=120) still blocks cleanly.
    """
    sql = "SELECT 1"
    for _ in range(55):
        sql = f"SELECT * FROM ({sql}) AS sub"
    res = validate_sql_ast(sql + ";", mode="query_only")
    assert res["ast_error"] is not None
    assert any(
        "AST_MAX_DEPTH_EXCEEDED" in err or "AST_COMPLEXITY_EXCEEDED" in err
        for err in res["forbidden_detected"]
    )


def test_phase1_missing_config_returns_evaluation_error_null_score():
    """
    Phase 1 Error Classification: Missing referenceQuery/expectedRows returns
    EVALUATION_ERROR with deterministicScore = None instead of fabricating 0/100.
    """
    from sql_runner import run_evaluation
    out = run_evaluation({
        "jobId": "phase1_cfg_err",
        "mode": "query_only",
        "studentSql": "SELECT 1;",
        "manifest": {
            "setupSql": "CREATE TABLE t (id INT); INSERT INTO t VALUES (1);",
            "testCases": [{"name": "Missing ref", "kind": "visible", "weight": 100}]
        }
    })
    assert out["status"] == "EVALUATION_ERROR"
    assert out["deterministicScore"] is None


def test_phase3_cte_delete_and_update_preserved():
    """
    Phase 3 Fix Verification (Module 3 - WITH cte DELETE/UPDATE & sqlglot splitting):
    ensure_terminating_semicolons and split_sql_statements preserve WITH ... DELETE,
    WITH ... UPDATE, multiple CTEs, dollar-quoted strings, and semicolons inside strings.
    """
    from schema_differ import split_sql_statements
    cte_delete = (
        "WITH stale AS (\n"
        "  SELECT id FROM orders WHERE status = 'cancelled'\n"
        ")\n"
        "DELETE FROM orders WHERE id IN (SELECT id FROM stale)"
    )
    out = ensure_terminating_semicolons(cte_delete)
    assert ");\nDELETE FROM" not in out
    assert len(split_sql_statements(out)) == 1

    cte_update = (
        "WITH a AS (SELECT id FROM t1),\n"
        "b AS (SELECT id FROM t2)\n"
        "UPDATE t1 SET flag = true WHERE id IN (SELECT id FROM b)"
    )
    out_upd = ensure_terminating_semicolons(cte_update)
    assert ");\nUPDATE" not in out_upd
    assert len(split_sql_statements(out_upd)) == 1

    multi = "SELECT 'a;b' AS s; DO $$ BEGIN PERFORM 1; END $$; SELECT 2;"
    stmts = split_sql_statements(multi)
    assert len(stmts) == 3
    assert "'a;b'" in stmts[0]
    assert "$$ BEGIN PERFORM 1; END $$" in stmts[1]


def test_phase2_ast_concept_no_arbitrary_multipliers():
    """
    Phase 2 Fix Verification:
    check_ast_concept_match no longer applies arbitrary 0.90 or 0.85 multipliers.
    """
    matched_explicit, factor_explicit, _ = check_ast_concept_match(
        "SELECT dept, COUNT(*) FROM employees GROUP BY dept ORDER BY dept DESC LIMIT 5;",
        "SELECT dept, COUNT(*) FROM employees GROUP BY dept ORDER BY dept DESC LIMIT 5;",
    )
    assert matched_explicit is True
    assert factor_explicit == 1.0

    matched_star, factor_star, _ = check_ast_concept_match(
        "SELECT * FROM employees ORDER BY id DESC;",
        "SELECT id, name FROM employees ORDER BY id DESC;",
    )
    assert matched_star is True
    assert factor_star == 1.0


def test_phase3_uncommented_heading_zero_deduction():
    """
    Phase 3 Fix Verification (Preprocessing diagnostics):
    Plain-English heading is recorded as informational only with deduction == 0.
    """
    sql = "Query 1: Find all active students in the cohort\nSELECT id, name FROM students;"
    _, _, diagnostics = sanitize_and_split_student_sql(sql)
    assert all(d.get("deduction", 0) == 0 for d in diagnostics)


def test_phase3_selection_policy_single_statement_rejects_ambiguous():
    """
    Phase 3 Fix Verification (Submission-Unit Selection):
    selection_policy='single_statement' rejects >1 unrelated statements instead of cherry-picking.
    """
    from sql_runner import _evaluate_candidates
    comp_res, _, _, _, _, _ = _evaluate_candidates(
        runner=None,
        cand_queries=["SELECT 1;", "SELECT 2;"],
        ref_query="SELECT 2;",
        expected_rows=[[2]],
        expected_cols=["?column?"],
        enforce_order=False,
        enforce_col_names=False,
        max_rows=100,
        selection_policy="single_statement",
    )
    assert comp_res["passed"] is False
    assert "Ambiguous submission" in comp_res["reason"]


def _load_central_evaluator_env():
    import os
    from pathlib import Path
    env_path = Path(__file__).resolve().parents[3] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def test_phase4_role_isolation_resource_limits_and_cleanup():
    """
    Phase 4 Verification (Live Docker Postgres):
    Enforces restricted runner_role, work_mem/temp_file_limit, read-only query mode,
    blocks public schema writes, and guarantees ephemeral schema cleanup.
    """
    import pytest
    _load_central_evaluator_env()
    from db_executor import SandboxedSqlRunner, connect_postgres, get_db_connection_params

    schema_name = None
    with SandboxedSqlRunner("phase4_iso_1", timeout_seconds=3) as runner:
        schema_name = runner.schema_name
        runner.load_fixture("CREATE TABLE secret_items (id INT, val TEXT); INSERT INTO secret_items VALUES (1, 'ok');")

        rows, _, _, _ = runner.execute_query(
            "SELECT current_user, current_setting('work_mem'), current_setting('temp_file_limit');",
            is_student=True,
        )
        assert rows[0][0] == runner.runner_role
        assert rows[0][1] == "16MB"
        assert rows[0][2] in ("64MB", "65536kB")

        with pytest.raises(Exception):
            runner.execute_query("DELETE FROM secret_items;", is_student=True)

        with pytest.raises(Exception):
            runner.execute_query("CREATE TABLE public.hack_tbl (id INT);", is_student=True)

    conn = connect_postgres(get_db_connection_params(), autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s;", (schema_name,))
            assert cur.fetchone() is None
    finally:
        conn.close()


def test_phase4_concurrent_evaluations_isolated():
    """
    Phase 4 Verification (Live Docker Postgres):
    Two concurrent SandboxedSqlRunner instances remain isolated with zero cross-schema leakage.
    """
    import threading
    _load_central_evaluator_env()
    from db_executor import SandboxedSqlRunner

    results = {}
    errors = []

    def run_job(tag: str, expected_val: int):
        try:
            with SandboxedSqlRunner(f"phase4_conc_{tag}", timeout_seconds=3) as runner:
                runner.load_fixture(f"CREATE TABLE t_{tag} (v INT); INSERT INTO t_{tag} VALUES ({expected_val});")
                rows, _, _, _ = runner.execute_query(f"SELECT v FROM t_{tag};", is_student=True)
                results[tag] = rows[0][0]
        except Exception as exc:
            errors.append((tag, str(exc)))

    t1 = threading.Thread(target=run_job, args=("a", 101))
    t2 = threading.Thread(target=run_job, args=("b", 202))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    assert results == {"a": 101, "b": 202}


def test_phase5_capability_registry_and_plan_builder():
    """
    Phase 5 Verification:
    Capability matrix + Evaluation Plan Builder validates dialects, adapters,
    circular dependencies, and topological ordering before execution.
    """
    from capability_registry import CAPABILITY_MATRIX, build_evaluation_plan
    from sql_runner import run_evaluation

    assert CAPABILITY_MATRIX["adapters"]["query_result"]["status"] == "SUPPORTED"
    assert CAPABILITY_MATRIX["adapters"]["db_objects"]["status"] == "EXPERIMENTAL"
    assert CAPABILITY_MATRIX["dialects"]["mysql"] == "UNSUPPORTED"

    # Reject unsupported dialect before execution
    out = run_evaluation({
        "jobId": "phase5_mysql",
        "mode": "query_only",
        "studentSql": "SELECT 1;",
        "manifest": {"dialect": "mysql", "referenceQuery": "SELECT 1;"}
    })
    assert out["status"] == "EVALUATION_ERROR"
    assert out["deterministicScore"] is None
    assert "UNSUPPORTED_DIALECT" in out["error"]

    # Detect circular dependency
    cyc = build_evaluation_plan({
        "testCases": [
            {"id": "t1", "name": "T1", "dependsOn": ["t2"]},
            {"id": "t2", "name": "T2", "dependsOn": ["t1"]},
        ]
    })
    assert cyc["valid"] is False
    assert any("CIRCULAR_DEPENDENCY" in e for e in cyc["errors"])

    # Topological sort orders schema_ddl (t_ddl) before query_result (t_q)
    plan = build_evaluation_plan({
        "testCases": [
            {"id": "t_q", "name": "Query", "validationType": "query_result", "dependsOn": ["t_ddl"]},
            {"id": "t_ddl", "name": "Schema", "validationType": "schema_ddl"},
        ]
    })
    assert plan["valid"] is True
    assert plan["ordered_test_indices"] == [1, 0]


def test_bug1_student_redeclared_dataset_matches_own_data():
    """
    Regression Fix (Modules 3, 4, 6):
    When student creates the same table with their own INSERT rows, referenceQuery
    runs against the student's dataset instead of comparing against teacher's global_setup.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = (
        "CREATE TABLE analytical_sales (id INT PRIMARY KEY, cat VARCHAR(30), rev NUMERIC(10,2));\n"
        "INSERT INTO analytical_sales VALUES (1, 'A', 100), (2, 'B', 200), (3, 'C', 300);\n"
        "SELECT COUNT(DISTINCT cat) FROM analytical_sales;"
    )
    out = run_evaluation({
        "jobId": "bug1_redeclared_dataset",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "setupSql": "CREATE TABLE analytical_sales (id INT PRIMARY KEY, cat VARCHAR(30), rev NUMERIC(10,2)); INSERT INTO analytical_sales VALUES (1, 'X', 50), (2, 'Y', 60);",
            "referenceScript": "SELECT COUNT(DISTINCT cat) FROM analytical_sales;",
            "testCases": [{
                "name": "Distinct Category Count",
                "kind": "visible",
                "weight": 100,
                "referenceQuery": "SELECT COUNT(DISTINCT cat) FROM analytical_sales;"
            }]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert out["testResults"][0]["passed"] is True


def test_bug2_keerthi_ddl_with_exploratory_select_gets_full_marks():
    """
    Regression Fix (Module 7 ERD):
    Exploratory SELECT * verification queries in a DDL script do not hijack
    SELECT 1; / schema_ddl deployability checks.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = KEERTHI_7MODULE_SQL + "\nSELECT * FROM corporate_stores;\nSELECT * FROM checkout_registers;\n"
    out = run_evaluation({
        "jobId": "bug2_keerthi_ddl_full",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "referenceScript": "CREATE TABLE corporate_stores (store_id integer PRIMARY KEY, city_location character varying(50)); CREATE TABLE checkout_registers (register_id integer PRIMARY KEY, hardware_model character varying(100), store_id integer REFERENCES corporate_stores(store_id));",
            "testCases": [
                {
                    "kind": "visible",
                    "name": "Schema DDL & Table Creation",
                    "weight": 30,
                    "referenceQuery": "SELECT table_name, column_name, data_type, character_maximum_length FROM information_schema.columns WHERE table_schema = current_schema() AND table_name IN ('corporate_stores', 'checkout_registers') ORDER BY table_name, ordinal_position;"
                },
                {
                    "kind": "hidden",
                    "name": "Primary & Foreign Key Constraints",
                    "weight": 25,
                    "referenceQuery": "SELECT tc.table_name, tc.constraint_type, kcu.column_name, ccu.table_name AS foreign_table, ccu.column_name AS foreign_column FROM information_schema.table_constraints tc JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema LEFT JOIN information_schema.constraint_column_usage ccu ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema WHERE tc.table_schema = current_schema() AND tc.table_name IN ('corporate_stores', 'checkout_registers') AND tc.constraint_type IN ('PRIMARY KEY', 'FOREIGN KEY') ORDER BY tc.table_name, tc.constraint_type;"
                },
                {"kind": "hidden", "name": "Script Execution & Dependency Ordering", "weight": 25, "referenceQuery": "SELECT 1;"},
                {"kind": "hidden", "name": "PostgreSQL Syntax Accuracy & Deployability", "weight": 20, "referenceQuery": "SELECT 1;"}
            ]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])


def test_search_paths_pg_indexes_lpad_random_explain():
    """
    Regression Fix (Practice Lab: Generating Performance Search Paths):
    1. pg_indexes is recognized as a catalog query and scoped to current_schema().
    2. LPAD (pad), RANDOM() (rand), and EXPLAIN are permitted in script mode.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = (
        "CREATE TABLE lab_products (product_sku VARCHAR(50) PRIMARY KEY, product_serial_code VARCHAR(100) NOT NULL, wholesale_cost DECIMAL(10,2));\n"
        "INSERT INTO lab_products (product_sku, product_serial_code, wholesale_cost) VALUES\n"
        "('SKU-100', 'SER-999-AAA', 45.00), ('SKU-200', 'SER-888-BBB', 120.50);\n"
        "INSERT INTO lab_products (product_sku, product_serial_code, wholesale_cost)\n"
        "SELECT 'SKU-BULK-' || LPAD(i::text, 3, '0'), 'SER-' || i::text, ROUND((RANDOM() * 100)::numeric, 2) FROM generate_series(1, 5) AS i;\n"
        "CREATE INDEX idx_serial ON lab_products(product_serial_code);\n"
        "EXPLAIN SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';\n"
        "SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';"
    )
    out = run_evaluation({
        "jobId": "search_paths_idx",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "referenceScript": (
                "CREATE TABLE lab_products (product_sku VARCHAR(50) PRIMARY KEY, product_serial_code VARCHAR(100) NOT NULL, wholesale_cost DECIMAL(10,2)); "
                "INSERT INTO lab_products VALUES ('SKU-100', 'SER-999-AAA', 45.00), ('SKU-200', 'SER-888-BBB', 120.50);"
            ),
            "testCases": [
                {
                    "kind": "hidden",
                    "name": "Index Creation on Serial Code",
                    "weight": 50,
                    "referenceQuery": "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'lab_products' AND indexdef LIKE '%product_serial_code%';"
                },
                {
                    "kind": "hidden",
                    "name": "Filtered Search Query & Execution",
                    "weight": 50,
                    "referenceQuery": "SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';"
                }
            ]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])


def test_module5_custom_dataset_with_empty_setupsql_and_wrong_table_notice():
    """
    Regression Fix (Module 5 - Tulasi custom dataset & wrong-assignment notice):
    1. When setupSql is empty and student creates+populates referenceScript tables cleanly
       with their own sample rows, evaluation compares against student's dataset.
    2. Submitting completely unrelated tables adds an explicit wrong-assignment notice.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    manifest = {
        "mode": "script",
        "referenceScript": (
            "CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR(50)); "
            "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT); "
            "INSERT INTO customers VALUES (1, 'Alice'), (2, 'Charlie'); "
            "INSERT INTO orders VALUES (10, 1);"
        ),
        "testCases": [{
            "kind": "visible",
            "name": "LEFT JOIN",
            "weight": 100,
            "referenceQuery": "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
        }]
    }

    tulasi_sql = (
        "CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR(50));\n"
        "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT);\n"
        "INSERT INTO customers VALUES (1, 'Alice'), (2, 'Charlie'), (3, 'Ethan');\n"
        "INSERT INTO orders VALUES (10, 1), (11, 3);\n"
        "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
    )
    out = run_evaluation({"jobId": "mod5_tulasi_custom", "mode": "script", "studentSql": tulasi_sql, "manifest": manifest})
    assert out["deterministicScore"] == 100.0

    wrong_sql = "CREATE TABLE unrelated_xyz (id INT PRIMARY KEY); SELECT * FROM unrelated_xyz;"
    out_wrong = run_evaluation({"jobId": "mod5_wrong_tbl", "mode": "script", "studentSql": wrong_sql, "manifest": manifest})
    assert any("Wrong assignment or table mismatch" in n for n in out_wrong["normalizationNotices"])

    # 3. Student submits only SELECT queries with leading /* */ and -- comments when setupSql=''
    reena_select_only = (
        "/* Header comment */\n"
        "-- Task 2: LEFT JOIN explanation\n"
        "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
    )
    out_reena = run_evaluation({"jobId": "mod5_reena_select_only", "mode": "script", "studentSql": reena_select_only, "manifest": manifest})
    assert out_reena["deterministicScore"] == 100.0


def test_logic_first_custom_table_names_mapped():
    """
    Logic-First Grading (Module 3 - Product_inventorys / college_students):
    Student creates Product_inventorys (or college_students) and queries that same table;
    evaluator maps it to canonical product_inventory (or students) and grades SQL logic.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    akhila_sql = (
        "CREATE TABLE product_inventorys (product_id INT PRIMARY KEY, product_name VARCHAR(100), wholesale_cost DECIMAL(10,2));\n"
        "INSERT INTO PRODUCT_inventorys VALUES (1,'laptop',800), (2,'phone',600), (3,'table',300), (4,'chair',200), (5,'keyboard',150);\n"
        "SELECT product_name, wholesale_cost FROM product_inventorys ORDER BY wholesale_cost DESC LIMIT 3;"
    )
    out = run_evaluation({
        "jobId": "logic_first_tbl",
        "mode": "script",
        "studentSql": akhila_sql,
        "manifest": {
            "mode": "script",
            "setupSql": "CREATE TABLE product_inventory (product_name VARCHAR(100), wholesale_cost DECIMAL(10,2)); INSERT INTO product_inventory VALUES ('Laptop', 50000), ('Monitor', 15000), ('Printer', 10000), ('Keyboard', 3000);",
            "referenceScript": "SELECT product_name, wholesale_cost FROM product_inventory ORDER BY wholesale_cost DESC LIMIT 3;",
            "testCases": [{
                "kind": "visible",
                "name": "Top 3",
                "weight": 100,
                "enforceOrder": True,
                "referenceQuery": "SELECT product_name, wholesale_cost FROM product_inventory ORDER BY wholesale_cost DESC LIMIT 3;"
            }]
        }
    })
    assert out["deterministicScore"] == 100.0


def test_clause_affinity_picks_matching_failed_query():
    """
    Diagnostic Fix: When all candidate SELECTs fail (score=0), _clause_affinity selects
    the closest matching query (e.g. GROUP BY) rather than defaulting to Query #1.
    """
    from sql_runner import _clause_affinity
    ref = "SELECT product_category, SUM(total_revenue), SUM(units_sold) FROM analytical_sales GROUP BY product_category;"
    q1 = "SELECT SUM(total_revenue) AS gross_revenue, AVG(total_revenue), COUNT(*), MIN(total_revenue), MAX(total_revenue) FROM analytical_sales;"
    q3 = "SELECT SUM(total_revenue) AS category_revenue, COUNT(units_sold) AS total_units_solds FROM analytical_sales GROUP BY product_category;"
    assert _clause_affinity(q3, ref, ["category_revenue", "total_units_solds"], ["product_category", "sum", "sum"]) > _clause_affinity(q1, ref, ["a", "b", "c", "d", "e"], ["product_category", "sum", "sum"])


def test_quoted_uppercase_ddl_identifiers_match_catalog():
    """
    Regression Fix (Afreen Marwa Khatoon - Module 7 ERD):
    Double-quoted uppercase identifiers ("CORPORATE_STORES", "STORE_ID") match
    lowercase information_schema checks without affecting other assignments.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = (
        'CREATE TABLE IF NOT EXISTS public."CORPORATE_STORES" (\n'
        '    "STORE_ID" integer,\n'
        '    "CITY_LOCATION" character varying(50),\n'
        '    PRIMARY KEY ("STORE_ID")\n'
        ');\n'
        'CREATE TABLE IF NOT EXISTS public."CHECKOUT_REGISTERS" (\n'
        '    "REGISTER_ID" integer,\n'
        '    "HARDWARE_MODEL" character varying(100),\n'
        '    "STORE_ID" integer,\n'
        '    PRIMARY KEY ("REGISTER_ID")\n'
        ');\n'
        'ALTER TABLE IF EXISTS public."CHECKOUT_REGISTERS"\n'
        '    ADD CONSTRAINT "STORE_ID" FOREIGN KEY ("STORE_ID")\n'
        '    REFERENCES public."CORPORATE_STORES" ("STORE_ID");\n'
    )
    out = run_evaluation({
        "jobId": "quoted_upper_ddl",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "referenceScript": "CREATE TABLE corporate_stores (store_id integer PRIMARY KEY, city_location character varying(50)); CREATE TABLE checkout_registers (register_id integer PRIMARY KEY, hardware_model character varying(100), store_id integer REFERENCES corporate_stores(store_id));",
            "testCases": [
                {
                    "kind": "visible",
                    "name": "Schema DDL & Table Creation",
                    "weight": 30,
                    "referenceQuery": "SELECT table_name, column_name, data_type, character_maximum_length FROM information_schema.columns WHERE table_schema = current_schema() AND table_name IN ('corporate_stores', 'checkout_registers') ORDER BY table_name, ordinal_position;"
                },
                {
                    "kind": "hidden",
                    "name": "Primary & Foreign Key Constraints",
                    "weight": 25,
                    "referenceQuery": "SELECT tc.table_name, tc.constraint_type, kcu.column_name, ccu.table_name AS foreign_table, ccu.column_name AS foreign_column FROM information_schema.table_constraints tc JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema LEFT JOIN information_schema.constraint_column_usage ccu ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema WHERE tc.table_schema = current_schema() AND tc.table_name IN ('corporate_stores', 'checkout_registers') AND tc.constraint_type IN ('PRIMARY KEY', 'FOREIGN KEY') ORDER BY tc.table_name, tc.constraint_type;"
                },
                {"kind": "hidden", "name": "Script Execution & Dependency Ordering", "weight": 25, "referenceQuery": "SELECT 1;"},
                {"kind": "hidden", "name": "PostgreSQL Syntax Accuracy & Deployability", "weight": 20, "referenceQuery": "SELECT 1;"}
            ]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])


def test_search_paths_pg_indexes_lpad_random_explain():
    """
    Regression Fix (Practice Lab: Generating Performance Search Paths):
    1. pg_indexes is recognized as a catalog query and scoped to current_schema().
    2. LPAD (pad), RANDOM() (rand), and EXPLAIN are permitted in script mode.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = (
        "CREATE TABLE lab_products (product_sku VARCHAR(50) PRIMARY KEY, product_serial_code VARCHAR(100) NOT NULL, wholesale_cost DECIMAL(10,2));\n"
        "INSERT INTO lab_products (product_sku, product_serial_code, wholesale_cost) VALUES\n"
        "('SKU-100', 'SER-999-AAA', 45.00), ('SKU-200', 'SER-888-BBB', 120.50);\n"
        "INSERT INTO lab_products (product_sku, product_serial_code, wholesale_cost)\n"
        "SELECT 'SKU-BULK-' || LPAD(i::text, 3, '0'), 'SER-' || i::text, ROUND((RANDOM() * 100)::numeric, 2) FROM generate_series(1, 5) AS i;\n"
        "CREATE INDEX idx_serial ON lab_products(product_serial_code);\n"
        "EXPLAIN SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';\n"
        "SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';"
    )
    out = run_evaluation({
        "jobId": "search_paths_idx",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "referenceScript": (
                "CREATE TABLE lab_products (product_sku VARCHAR(50) PRIMARY KEY, product_serial_code VARCHAR(100) NOT NULL, wholesale_cost DECIMAL(10,2)); "
                "INSERT INTO lab_products VALUES ('SKU-100', 'SER-999-AAA', 45.00), ('SKU-200', 'SER-888-BBB', 120.50);"
            ),
            "testCases": [
                {
                    "kind": "hidden",
                    "name": "Index Creation on Serial Code",
                    "weight": 50,
                    "referenceQuery": "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'lab_products' AND indexdef LIKE '%product_serial_code%';"
                },
                {
                    "kind": "hidden",
                    "name": "Filtered Search Query & Execution",
                    "weight": 50,
                    "referenceQuery": "SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';"
                }
            ]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])


def test_module5_custom_dataset_with_empty_setupsql_and_wrong_table_notice():
    """
    Regression Fix (Module 5 - Tulasi custom dataset & wrong-assignment notice):
    1. When setupSql is empty and student creates+populates referenceScript tables cleanly
       with their own sample rows, evaluation compares against student's dataset.
    2. Submitting completely unrelated tables adds an explicit wrong-assignment notice.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    manifest = {
        "mode": "script",
        "referenceScript": (
            "CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR(50)); "
            "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT); "
            "INSERT INTO customers VALUES (1, 'Alice'), (2, 'Charlie'); "
            "INSERT INTO orders VALUES (10, 1);"
        ),
        "testCases": [{
            "kind": "visible",
            "name": "LEFT JOIN",
            "weight": 100,
            "referenceQuery": "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
        }]
    }

    tulasi_sql = (
        "CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR(50));\n"
        "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT);\n"
        "INSERT INTO customers VALUES (1, 'Alice'), (2, 'Charlie'), (3, 'Ethan');\n"
        "INSERT INTO orders VALUES (10, 1), (11, 3);\n"
        "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
    )
    out = run_evaluation({"jobId": "mod5_tulasi_custom", "mode": "script", "studentSql": tulasi_sql, "manifest": manifest})
    assert out["deterministicScore"] == 100.0

    wrong_sql = "CREATE TABLE unrelated_xyz (id INT PRIMARY KEY); SELECT * FROM unrelated_xyz;"
    out_wrong = run_evaluation({"jobId": "mod5_wrong_tbl", "mode": "script", "studentSql": wrong_sql, "manifest": manifest})
    assert any("Wrong assignment or table mismatch" in n for n in out_wrong["normalizationNotices"])

    # 3. Student submits only SELECT queries with leading /* */ and -- comments when setupSql=''
    reena_select_only = (
        "/* Header comment */\n"
        "-- Task 2: LEFT JOIN explanation\n"
        "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
    )
    out_reena = run_evaluation({"jobId": "mod5_reena_select_only", "mode": "script", "studentSql": reena_select_only, "manifest": manifest})
    assert out_reena["deterministicScore"] == 100.0


def test_logic_first_custom_table_names_mapped():
    """
    Logic-First Grading (Module 3 - Product_inventorys / college_students):
    Student creates Product_inventorys (or college_students) and queries that same table;
    evaluator maps it to canonical product_inventory (or students) and grades SQL logic.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    akhila_sql = (
        "CREATE TABLE product_inventorys (product_id INT PRIMARY KEY, product_name VARCHAR(100), wholesale_cost DECIMAL(10,2));\n"
        "INSERT INTO PRODUCT_inventorys VALUES (1,'laptop',800), (2,'phone',600), (3,'table',300), (4,'chair',200), (5,'keyboard',150);\n"
        "SELECT product_name, wholesale_cost FROM product_inventorys ORDER BY wholesale_cost DESC LIMIT 3;"
    )
    out = run_evaluation({
        "jobId": "logic_first_tbl",
        "mode": "script",
        "studentSql": akhila_sql,
        "manifest": {
            "mode": "script",
            "setupSql": "CREATE TABLE product_inventory (product_name VARCHAR(100), wholesale_cost DECIMAL(10,2)); INSERT INTO product_inventory VALUES ('Laptop', 50000), ('Monitor', 15000), ('Printer', 10000), ('Keyboard', 3000);",
            "referenceScript": "SELECT product_name, wholesale_cost FROM product_inventory ORDER BY wholesale_cost DESC LIMIT 3;",
            "testCases": [{
                "kind": "visible",
                "name": "Top 3",
                "weight": 100,
                "enforceOrder": True,
                "referenceQuery": "SELECT product_name, wholesale_cost FROM product_inventory ORDER BY wholesale_cost DESC LIMIT 3;"
            }]
        }
    })
    assert out["deterministicScore"] == 100.0


def test_unrelated_ddl_without_select_gets_zero_on_query_assignment():
    """
    Regression Fix (Module 6 false positive):
    Submitting unrelated DDL (e.g. corporate_stores) with zero SELECT queries to a
    SELECT/pattern-matching assignment must score 0.0, never 100.0 from global_setup.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    out = run_evaluation({
        "jobId": "unrelated_ddl_no_select",
        "mode": "script",
        "studentSql": (
            "CREATE TABLE corporate_stores (store_id INT PRIMARY KEY, city VARCHAR(50));\n"
            "CREATE TABLE checkout_registers (register_id INT PRIMARY KEY, store_id INT);\n"
            "ALTER TABLE checkout_registers ADD CONSTRAINT fk_s FOREIGN KEY (store_id) REFERENCES corporate_stores(store_id) ON UPDATE NO ACTION ON DELETE NO ACTION;"
        ),
        "manifest": {
            "mode": "script",
            "setupSql": "CREATE TABLE products (id INT PRIMARY KEY, product_description TEXT); INSERT INTO products VALUES (1, 'Wireless Mouse');",
            "referenceScript": "SELECT * FROM products WHERE product_description LIKE '%Wireless%';",
            "testCases": [{
                "kind": "visible",
                "name": "LIKE Wildcard Pattern Matching",
                "weight": 100,
                "referenceQuery": "SELECT * FROM products WHERE product_description LIKE '%Wireless%';"
            }]
        }
    })
    assert out["deterministicScore"] == 0.0
    assert out["testResults"][0]["passed"] is False


def test_module8_ddl_dml_state_and_scoped_catalog():
    """
    Regression Fix (Module 8 - Window Ranks):
    1. information_schema.columns without table_schema is auto-scoped to current_schema().
    2. 'Data Insertion & DML Records' checks table state directly rather than grading RANK() query.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = (
        "CREATE TABLE lab_staff (staff_id INT PRIMARY KEY, dept_name VARCHAR(30), staff_name VARCHAR(50), performance_score INT);\n"
        "INSERT INTO lab_staff VALUES (101, 'Sales', 'Arjun', 95), (102, 'Sales', 'Priya', 95), (103, 'Sales', 'Rahul', 88), (104, 'Support', 'Sneha', 92);\n"
        "SELECT dept_name, staff_name, performance_score,\n"
        "  RANK() OVER (PARTITION BY dept_name ORDER BY performance_score DESC) AS rnk,\n"
        "  DENSE_RANK() OVER (PARTITION BY dept_name ORDER BY performance_score DESC) AS dense_rnk\n"
        "FROM lab_staff;"
    )
    out = run_evaluation({
        "jobId": "mod8_state_and_catalog",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "referenceScript": (
                "CREATE TABLE lab_staff (staff_id INT PRIMARY KEY, dept_name VARCHAR(30), staff_name VARCHAR(50), performance_score INT); "
                "INSERT INTO lab_staff VALUES (101, 'Sales', 'Arjun', 95), (102, 'Sales', 'Priya', 95), (103, 'Sales', 'Rahul', 88), (104, 'Support', 'Sneha', 92);"
            ),
            "testCases": [
                {
                    "kind": "visible",
                    "name": "Schema DDL & Table Creation",
                    "weight": 20,
                    "enforceOrder": True,
                    "referenceQuery": "SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_name = 'lab_staff' ORDER BY ordinal_position;"
                },
                {
                    "kind": "visible",
                    "name": "Data Insertion & DML Records",
                    "weight": 20,
                    "enforceOrder": True,
                    "referenceQuery": "SELECT staff_id, dept_name, staff_name, performance_score FROM lab_staff ORDER BY staff_id;"
                },
                {
                    "kind": "hidden",
                    "name": "Window Function Syntax & Partitioning",
                    "weight": 60,
                    "enforceOrder": True,
                    "referenceQuery": "SELECT dept_name, staff_name, performance_score, RANK() OVER (PARTITION BY dept_name ORDER BY performance_score DESC) AS rnk, DENSE_RANK() OVER (PARTITION BY dept_name ORDER BY performance_score DESC) AS dense_rnk FROM lab_staff ORDER BY dept_name, performance_score DESC, staff_name;"
                }
            ]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])


def test_search_paths_pg_indexes_lpad_random_explain():
    """
    Regression Fix (Practice Lab: Generating Performance Search Paths):
    1. pg_indexes is recognized as a catalog query and scoped to current_schema().
    2. LPAD (pad), RANDOM() (rand), and EXPLAIN are permitted in script mode.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    student_sql = (
        "CREATE TABLE lab_products (product_sku VARCHAR(50) PRIMARY KEY, product_serial_code VARCHAR(100) NOT NULL, wholesale_cost DECIMAL(10,2));\n"
        "INSERT INTO lab_products (product_sku, product_serial_code, wholesale_cost) VALUES\n"
        "('SKU-100', 'SER-999-AAA', 45.00), ('SKU-200', 'SER-888-BBB', 120.50);\n"
        "INSERT INTO lab_products (product_sku, product_serial_code, wholesale_cost)\n"
        "SELECT 'SKU-BULK-' || LPAD(i::text, 3, '0'), 'SER-' || i::text, ROUND((RANDOM() * 100)::numeric, 2) FROM generate_series(1, 5) AS i;\n"
        "CREATE INDEX idx_serial ON lab_products(product_serial_code);\n"
        "EXPLAIN SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';\n"
        "SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';"
    )
    out = run_evaluation({
        "jobId": "search_paths_idx",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "referenceScript": (
                "CREATE TABLE lab_products (product_sku VARCHAR(50) PRIMARY KEY, product_serial_code VARCHAR(100) NOT NULL, wholesale_cost DECIMAL(10,2)); "
                "INSERT INTO lab_products VALUES ('SKU-100', 'SER-999-AAA', 45.00), ('SKU-200', 'SER-888-BBB', 120.50);"
            ),
            "testCases": [
                {
                    "kind": "hidden",
                    "name": "Index Creation on Serial Code",
                    "weight": 50,
                    "referenceQuery": "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'lab_products' AND indexdef LIKE '%product_serial_code%';"
                },
                {
                    "kind": "hidden",
                    "name": "Filtered Search Query & Execution",
                    "weight": 50,
                    "referenceQuery": "SELECT * FROM lab_products WHERE product_serial_code = 'SER-888-BBB';"
                }
            ]
        }
    })
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])


def test_module5_custom_dataset_with_empty_setupsql_and_wrong_table_notice():
    """
    Regression Fix (Module 5 - Tulasi custom dataset & wrong-assignment notice):
    1. When setupSql is empty and student creates+populates referenceScript tables cleanly
       with their own sample rows, evaluation compares against student's dataset.
    2. Submitting completely unrelated tables adds an explicit wrong-assignment notice.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    manifest = {
        "mode": "script",
        "referenceScript": (
            "CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR(50)); "
            "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT); "
            "INSERT INTO customers VALUES (1, 'Alice'), (2, 'Charlie'); "
            "INSERT INTO orders VALUES (10, 1);"
        ),
        "testCases": [{
            "kind": "visible",
            "name": "LEFT JOIN",
            "weight": 100,
            "referenceQuery": "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
        }]
    }

    tulasi_sql = (
        "CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR(50));\n"
        "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT);\n"
        "INSERT INTO customers VALUES (1, 'Alice'), (2, 'Charlie'), (3, 'Ethan');\n"
        "INSERT INTO orders VALUES (10, 1), (11, 3);\n"
        "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
    )
    out = run_evaluation({"jobId": "mod5_tulasi_custom", "mode": "script", "studentSql": tulasi_sql, "manifest": manifest})
    assert out["deterministicScore"] == 100.0

    wrong_sql = "CREATE TABLE unrelated_xyz (id INT PRIMARY KEY); SELECT * FROM unrelated_xyz;"
    out_wrong = run_evaluation({"jobId": "mod5_wrong_tbl", "mode": "script", "studentSql": wrong_sql, "manifest": manifest})
    assert any("Wrong assignment or table mismatch" in n for n in out_wrong["normalizationNotices"])

    # 3. Student submits only SELECT queries with leading /* */ and -- comments when setupSql=''
    reena_select_only = (
        "/* Header comment */\n"
        "-- Task 2: LEFT JOIN explanation\n"
        "SELECT c.customer_name, o.order_id FROM customers c LEFT JOIN orders o ON c.customer_id = o.customer_id ORDER BY c.customer_name, o.order_id;"
    )
    out_reena = run_evaluation({"jobId": "mod5_reena_select_only", "mode": "script", "studentSql": reena_select_only, "manifest": manifest})
    assert out_reena["deterministicScore"] == 100.0


def test_logic_first_custom_table_names_mapped():
    """
    Logic-First Grading (Module 3 - Product_inventorys / college_students):
    Student creates Product_inventorys (or college_students) and queries that same table;
    evaluator maps it to canonical product_inventory (or students) and grades SQL logic.
    """
    _load_central_evaluator_env()
    from sql_runner import run_evaluation

    akhila_sql = (
        "CREATE TABLE product_inventorys (product_id INT PRIMARY KEY, product_name VARCHAR(100), wholesale_cost DECIMAL(10,2));\n"
        "INSERT INTO PRODUCT_inventorys VALUES (1,'laptop',800), (2,'phone',600), (3,'table',300), (4,'chair',200), (5,'keyboard',150);\n"
        "SELECT product_name, wholesale_cost FROM product_inventorys ORDER BY wholesale_cost DESC LIMIT 3;"
    )
    out = run_evaluation({
        "jobId": "logic_first_tbl",
        "mode": "script",
        "studentSql": akhila_sql,
        "manifest": {
            "mode": "script",
            "setupSql": "CREATE TABLE product_inventory (product_name VARCHAR(100), wholesale_cost DECIMAL(10,2)); INSERT INTO product_inventory VALUES ('Laptop', 50000), ('Monitor', 15000), ('Printer', 10000), ('Keyboard', 3000);",
            "referenceScript": "SELECT product_name, wholesale_cost FROM product_inventory ORDER BY wholesale_cost DESC LIMIT 3;",
            "testCases": [{
                "kind": "visible",
                "name": "Top 3",
                "weight": 100,
                "enforceOrder": True,
                "referenceQuery": "SELECT product_name, wholesale_cost FROM product_inventory ORDER BY wholesale_cost DESC LIMIT 3;"
            }]
        }
    })
    assert out["deterministicScore"] == 100.0


def test_module2_create_database_smoke_check_and_public_catalog():
    """
    Regression Fix (Module 2 - Relational Database Design):
    1. CREATE DATABASE ...; in script mode is safely skipped instead of failing AST guard.
    2. DROP DATABASE ...; remains blocked.
    3. SELECT 1 AS valid_connection; is treated as a DDL smoke check.
    4. information_schema queries with table_schema = 'public' are auto-scoped to current_schema().
    """
    _load_central_evaluator_env()
    from ast_guard import validate_sql_ast
    from sql_runner import run_evaluation

    blocked = validate_sql_ast("DROP DATABASE prod_db;", mode="script")
    assert blocked["ast_error"] is not None
    assert len(blocked["forbidden_detected"]) > 0

    student_sql = (
        "CREATE DATABASE campus_store;\n"
        "CREATE TABLE stores (\n"
        "  store_id INT PRIMARY KEY,\n"
        "  store_code VARCHAR(20) UNIQUE NOT NULL\n"
        ");\n"
        "CREATE TABLE registers (\n"
        "  register_id INT PRIMARY KEY,\n"
        "  store_id INT NOT NULL REFERENCES stores(store_id)\n"
        ");\n"
        "INSERT INTO stores VALUES (1, 'STR-01');\n"
        "INSERT INTO registers VALUES (10, 1);\n"
        "SELECT * FROM stores;\n"
    )
    out = run_evaluation({
        "jobId": "mod2_create_db_smoke_public",
        "mode": "script",
        "studentSql": student_sql,
        "manifest": {
            "mode": "script",
            "testCases": [
                {
                    "kind": "visible",
                    "name": "Connection Smoke Check",
                    "weight": 20,
                    "referenceQuery": "SELECT 1 AS valid_connection;"
                },
                {
                    "kind": "hidden",
                    "name": "Tables Exist in Public Catalog",
                    "weight": 40,
                    "referenceQuery": "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_name IN ('stores', 'registers') ORDER BY table_name;"
                },
                {
                    "kind": "hidden",
                    "name": "Foreign Key Exists",
                    "weight": 40,
                    "referenceQuery": "SELECT constraint_type FROM information_schema.table_constraints WHERE table_schema = 'public' AND table_name = 'registers' AND constraint_type = 'FOREIGN KEY';"
                }
            ]
        }
    })
    assert out["status"] == "SUCCESS"
    assert out["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out["testResults"])
    assert any("Skipped CREATE DATABASE" in n for n in out["normalizationNotices"])


def test_module2_no_ref_autofixture_on_ddl_and_stray_prose_isolation():
    """
    Regression Fix (Module 2 false 100s & false 0s):
    1. Submitting only SELECT version(); to a schema/catalog assignment must NOT auto-load
       referenceScript tables into the sandbox and award 100/100.
    2. Stray prose headings / placeholders (e.g. '3 sql;', 'Create the Master Dimension Table;',
       'ALTER TABLE;') must NOT abort valid CREATE TABLE statements in the same script.
    3. Dangerous commands (COPY, GRANT) remain blocked.
    """
    _load_central_evaluator_env()
    from ast_guard import validate_sql_ast
    from sql_runner import run_evaluation

    assert validate_sql_ast("GRANT ALL ON TABLE stores TO public;", mode="script")["ast_error"] is not None
    assert validate_sql_ast("COPY stores FROM '/etc/passwd';", mode="script")["ast_error"] is not None

    manifest = {
        "mode": "script",
        "referenceScript": (
            "CREATE TABLE corporate_stores (store_id INT PRIMARY KEY, city_location VARCHAR(50) NOT NULL);\n"
            "CREATE TABLE daily_register_sales (transaction_id INT PRIMARY KEY, store_id INT REFERENCES corporate_stores(store_id), sale_amount DECIMAL(10,2) NOT NULL);"
        ),
        "testCases": [
            {
                "kind": "visible",
                "name": "Connection Check",
                "weight": 10,
                "referenceQuery": "SELECT 1 AS valid_connection;"
            },
            {
                "kind": "hidden",
                "name": "Tables Exist",
                "weight": 45,
                "referenceQuery": "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_name IN ('corporate_stores', 'daily_register_sales') ORDER BY table_name;"
            },
            {
                "kind": "hidden",
                "name": "Foreign Key Exists",
                "weight": 45,
                "referenceQuery": "SELECT constraint_type FROM information_schema.table_constraints WHERE table_schema = 'public' AND table_name = 'daily_register_sales' AND constraint_type = 'FOREIGN KEY';"
            }
        ]
    }

    # Case 1: SELECT version(); only -> must fail schema tests (10/100 max from smoke check)
    out_select_only = run_evaluation({
        "jobId": "mod2_select_only_no_ddl",
        "mode": "script",
        "studentSql": "SELECT version();",
        "manifest": manifest
    })
    assert out_select_only["deterministicScore"] < 20.0
    assert out_select_only["testResults"][1]["passed"] is False
    assert out_select_only["testResults"][2]["passed"] is False

    # Case 2: Valid DDL + stray prose headings / filename -> valid DDL still executes & scores 100
    out_with_prose = run_evaluation({
        "jobId": "mod2_stray_prose_isolated",
        "mode": "script",
        "studentSql": (
            "3 sql;\n"
            "Create the Master Dimension Table;\n"
            "CREATE TABLE corporate_stores (store_id INT PRIMARY KEY, city_location VARCHAR(50) NOT NULL);\n"
            "ALTER TABLE;\n"
            "CREATE TABLE daily_register_sales (transaction_id INT PRIMARY KEY, store_id INT REFERENCES corporate_stores(store_id), sale_amount DECIMAL(10,2) NOT NULL);\n"
        ),
        "manifest": manifest
    })
    assert out_with_prose["status"] == "SUCCESS"
    assert out_with_prose["deterministicScore"] == 100.0
    assert all(tr["passed"] is True for tr in out_with_prose["testResults"])

    # Case 3: Boolean/COUNT catalog queries with empty referenceScript must fail when schema is empty (False != True)
    out_bool_cat = run_evaluation({
        "jobId": "mod2_bool_catalog_empty_schema",
        "mode": "script",
        "studentSql": "SELECT 100 * 5 AS calculation_result;",
        "manifest": {
            "mode": "script",
            "referenceScript": "",
            "testCases": [
                {"kind": "visible", "name": "Connection", "weight": 10, "referenceQuery": "SELECT 1 AS valid_connection;"},
                {"kind": "hidden", "name": "Tables >= 2", "weight": 45, "referenceQuery": "SELECT COUNT(*) >= 2 AS valid_tables FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE';"},
                {"kind": "hidden", "name": "PK Exists", "weight": 45, "referenceQuery": "SELECT EXISTS (SELECT 1 FROM information_schema.table_constraints WHERE constraint_type = 'PRIMARY KEY' AND table_schema = 'public') AS valid_pk;"}
            ]
        }
    })
    assert out_bool_cat["deterministicScore"] == 10.0
    assert out_bool_cat["testResults"][1]["passed"] is False
    assert out_bool_cat["testResults"][2]["passed"] is False

    # Case 4: extract_expected_tables must never extract information_schema table names
    from schema_differ import extract_expected_tables
    cat_expected = extract_expected_tables({
        "testCases": [
            {"referenceQuery": "SELECT * FROM information_schema.tables;"},
            {"referenceQuery": "SELECT * FROM information_schema.table_constraints;"},
            {"referenceQuery": "SELECT * FROM information_schema.columns;"},
        ]
    })
    assert cat_expected == []
