"""
Tests for the sqlglot-based SQL analyzer.
Covers procedure, view, and table classification + dependency extraction.
"""
import pytest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services.analyzer import SQLAnalyzer


# ---------------------------------------------------------------------------
# Edge cases: empty / malformed input
# ---------------------------------------------------------------------------

class TestEdgeCases:

    def test_empty_ddl_procedure(self):
        result = SQLAnalyzer.analyze_procedure("EMPTY_SP", "", [])
        assert result["category"] == "Unknown"
        assert result["calls"] == []
        assert result["target_tables"] == []
        assert result["dependencies"] == []

    def test_empty_ddl_view(self):
        result = SQLAnalyzer.analyze_view("EMPTY_VIEW", "")
        assert result["category"] == "Unknown"
        assert result["dependencies"] == []

    def test_unparseable_sql_falls_back_to_regex(self):
        ddl = "GOBBLEDYGOOK INSERT INTO DW.TBL1 SELECT * FROM DW.SRC1; END JIBBERISH"
        writes = SQLAnalyzer.extract_write_tables(ddl)
        assert "DW.TBL1" in [w.upper() for w in writes]

    def test_no_dollar_body_uses_full_ddl(self):
        ddl = "INSERT INTO DW.TARGET SELECT * FROM DW.SOURCE;"
        result = SQLAnalyzer.analyze_procedure("NO_BODY", ddl, [])
        assert "DW.TARGET" in result["target_tables"]

    def test_normalize_skips_dollar_variables(self):
        ddl = "AS $$ SELECT * FROM $1; $$"
        tables = SQLAnalyzer.extract_read_tables(ddl)
        assert not any(t.startswith("$") for t in tables)

    def test_analyze_procedure_returns_all_keys(self):
        ddl = "AS $$ SELECT 1; $$"
        result = SQLAnalyzer.analyze_procedure("TEST", ddl, [])
        expected_keys = {"name", "object_type", "schema_name", "ddl", "category",
                         "reason", "loc", "calls", "called_by", "target_tables",
                         "dependencies", "source_hash", "language", "has_dynamic_sql",
                         "parse_method", "is_legacy", "legacy_reason",
                         "references_legacy"}
        assert set(result.keys()) == expected_keys

    def test_analyze_view_returns_all_keys(self):
        ddl = "CREATE VIEW V1 AS SELECT 1;"
        result = SQLAnalyzer.analyze_view("V1", ddl)
        expected_keys = {"name", "object_type", "schema_name", "ddl", "category",
                         "reason", "loc", "calls", "called_by", "target_tables",
                         "dependencies", "source_hash", "language", "has_dynamic_sql",
                         "parse_method", "is_legacy", "legacy_reason",
                         "references_legacy"}
        assert set(result.keys()) == expected_keys

    def test_analyze_table_returns_all_keys(self):
        result = SQLAnalyzer.analyze_table("T1", "CREATE TABLE T1 (id INT);")
        expected_keys = {"name", "object_type", "schema_name", "ddl", "category",
                         "reason", "loc", "calls", "called_by", "target_tables",
                         "dependencies", "source_hash", "language", "has_dynamic_sql",
                         "parse_method", "is_legacy", "legacy_reason",
                         "references_legacy"}
        assert set(result.keys()) == expected_keys


# ---------------------------------------------------------------------------
# Procedure analysis
# ---------------------------------------------------------------------------

class TestProcedureClassification:

    def test_transformation_pure_sql(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE LOAD_FACT_SALES()
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        INSERT INTO DW.FACT_SALES (product_id, qty, sale_date)
        SELECT p.id, s.quantity, s.sale_date
        FROM STAGING.RAW_SALES s
        JOIN DW.DIM_PRODUCT p ON s.sku = p.sku;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("LOAD_FACT_SALES", ddl, [])
        assert result["category"] == "Transformation"
        assert "candidato a dbt" in result["reason"]

    def test_orchestrator_calls_only(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE RUN_ALL()
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        CALL LOAD_DIM_PRODUCT();
        CALL LOAD_FACT_SALES();
        CALL LOAD_FACT_INVENTORY();
        $$;
        """
        known = ["LOAD_DIM_PRODUCT", "LOAD_FACT_SALES", "LOAD_FACT_INVENTORY"]
        result = SQLAnalyzer.analyze_procedure("RUN_ALL", ddl, known, called_by_count=0)
        assert result["category"] in ("Orchestrator", "Scheduler")

    def test_hybrid_calls_and_sql(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE REFRESH_INVENTORY()
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        TRUNCATE TABLE DW.FACT_INV;
        INSERT INTO DW.FACT_INV SELECT * FROM STAGING.INV_SNAPSHOT;
        CALL UPDATE_AGGREGATES();
        $$;
        """
        known = ["UPDATE_AGGREGATES"]
        result = SQLAnalyzer.analyze_procedure("REFRESH_INVENTORY", ddl, known, called_by_count=1)
        assert result["category"] == "Hybrid"

    def test_utility_called_by_many(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE LOG_ETL_STATUS(msg STRING)
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        INSERT INTO CONTROL.ETL_LOG (message, ts) VALUES (:msg, CURRENT_TIMESTAMP());
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("LOG_ETL_STATUS", ddl, [], called_by_count=5)
        assert result["category"] == "Utility"

    def test_loader_called_by_many_is_not_utility(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE LOAD_FACT_STOCK()
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        INSERT INTO DW.FACT_STOCK SELECT * FROM STAGING.RAW_STOCK;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("LOAD_FACT_STOCK", ddl, [], called_by_count=4)
        assert result["category"] == "Transformation"

    def test_read_only_checker_called_by_many_is_utility(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE CHECK_ROW_COUNT()
        RETURNS NUMBER
        LANGUAGE SQL
        AS $$
        SELECT COUNT(*) FROM DW.FACT_STOCK;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("CHECK_ROW_COUNT", ddl, [], called_by_count=3)
        assert result["category"] == "Utility"

    def test_js_loader_called_by_many_is_not_utility(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE LOAD_STOCK_JS()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        snowflake.execute({sqlText: "INSERT INTO DW.FACT_STOCK SELECT * FROM STAGING.RAW_STOCK"});
        return 'ok';
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("LOAD_STOCK_JS", ddl, [], called_by_count=2)
        assert result["category"] == "Transformation"

    def test_classify_procedure_moves_data_flag(self):
        ddl = "CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL AS $$ INSERT INTO A SELECT * FROM B; $$;"
        assert SQLAnalyzer.classify_procedure("P", ddl, 0, 3)[0] == "Utility"
        assert SQLAnalyzer.classify_procedure("P", ddl, 0, 3, moves_data=True)[0] == "Transformation"

    def test_etl_control(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE BATCH_SCHEDULER()
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        UPDATE CONTROL.ETL_BATCH SET STATUS = 'RUNNING' WHERE BATCH_ID = 100;
        CALL LOAD_ALL_DIMS();
        $$;
        """
        known = ["LOAD_ALL_DIMS"]
        result = SQLAnalyzer.analyze_procedure("BATCH_SCHEDULER", ddl, known, called_by_count=0)
        assert result["category"] == "ETL Control"

    def test_legacy_detection(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE OLD_JUNK_LOADER()
        RETURNS STRING
        LANGUAGE SQL
        AS $$
        SELECT * FROM JUNK.TEMP_TABLE;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("OLD_JUNK_LOADER", ddl, [], schema_name="DW")
        assert result["category"] == "Unknown"
        assert result["is_legacy"] is True
        assert "JUNK" in result["legacy_reason"]

    def test_legacy_preserves_real_category(self):
        """Legacy flag does not override the real structural category."""
        ddl = """
        CREATE OR REPLACE PROCEDURE FIX_BAK_TABLE()
        RETURNS STRING LANGUAGE SQL
        AS $$
        UPDATE DW_BAK.OLD_TABLE SET status = 'FIXED';
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("FIX_BAK_TABLE", ddl, [])
        assert result["category"] == "Transformation"
        assert result["is_legacy"] is True
        assert "BAK" in result["legacy_reason"]

    def test_legacy_no_false_match_device(self):
        """DEVICE should not trigger legacy — DEV requires a non-word boundary."""
        ddl = """
        CREATE OR REPLACE PROCEDURE LOAD_DEVICE_DATA()
        RETURNS STRING LANGUAGE SQL
        AS $$
        INSERT INTO DW.DIM_DEVICE SELECT * FROM STAGING.RAW_DEVICES;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("LOAD_DEVICE_DATA", ddl, [])
        assert result["is_legacy"] is False

    def test_legacy_no_false_match_bakery(self):
        """BAKERY should not trigger legacy — BAK requires a non-word boundary."""
        ddl = """
        CREATE OR REPLACE PROCEDURE PROCESS_BAKERY()
        RETURNS STRING LANGUAGE SQL
        AS $$
        INSERT INTO DW.DIM_BAKERY SELECT * FROM STAGING.RAW_BAKERY;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("PROCESS_BAKERY", ddl, [])
        assert result["is_legacy"] is False

    def test_unknown_no_ops_no_calls(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE DO_NOTHING()
        RETURNS STRING LANGUAGE SQL
        AS $$
        SELECT 1;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("DO_NOTHING", ddl, [])
        assert result["category"] == "Unknown"

    def test_scheduler_root_with_keyword(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE DAILY_REFRESH()
        RETURNS STRING LANGUAGE SQL
        AS $$
        CALL LOAD_A();
        CALL LOAD_B();
        $$;
        """
        known = ["LOAD_A", "LOAD_B"]
        result = SQLAnalyzer.analyze_procedure("DAILY_REFRESH", ddl, known, called_by_count=0)
        assert result["category"] in ("Scheduler", "ETL Control")

    def test_hybrid_mostly_sql(self):
        """High SQL-to-call ratio → Hybrid with 'Mostly transformation' reason."""
        ddl = """
        CREATE OR REPLACE PROCEDURE LOAD_AND_CALL()
        RETURNS STRING LANGUAGE SQL
        AS $$
        INSERT INTO T1 SELECT * FROM S1;
        INSERT INTO T2 SELECT * FROM S2;
        INSERT INTO T3 SELECT * FROM S3;
        INSERT INTO T4 SELECT * FROM S4;
        CALL NOTIFY_DONE();
        $$;
        """
        known = ["NOTIFY_DONE"]
        result = SQLAnalyzer.analyze_procedure("LOAD_AND_CALL", ddl, known, called_by_count=1)
        assert result["category"] == "Hybrid"
        assert "transformación" in result["reason"].lower()

    def test_hybrid_mostly_calls(self):
        """Low SQL-to-call ratio → Hybrid with 'Mostly orchestration' reason."""
        ddl = """
        CREATE OR REPLACE PROCEDURE ORCHESTRATE_PLUS()
        RETURNS STRING LANGUAGE SQL
        AS $$
        CALL STEP_A();
        CALL STEP_B();
        CALL STEP_C();
        INSERT INTO DW.LOG SELECT 'done';
        $$;
        """
        known = ["STEP_A", "STEP_B", "STEP_C"]
        result = SQLAnalyzer.analyze_procedure("ORCHESTRATE_PLUS", ddl, known, called_by_count=1)
        assert result["category"] == "Hybrid"
        assert "orquestación" in result["reason"].lower()


# ---------------------------------------------------------------------------
# Dependency extraction
# ---------------------------------------------------------------------------

class TestDependencyExtraction:

    def test_extract_read_tables(self):
        ddl = """
        AS $$
        SELECT a.id, b.name
        FROM SCHEMA1.TABLE_A a
        JOIN SCHEMA1.TABLE_B b ON a.id = b.a_id
        WHERE a.active = 1;
        $$
        """
        tables = SQLAnalyzer.extract_read_tables(ddl)
        names = [t.upper() for t in tables]
        assert "SCHEMA1.TABLE_A" in names
        assert "SCHEMA1.TABLE_B" in names

    def test_extract_write_tables(self):
        ddl = """
        AS $$
        INSERT INTO DW.FACT_SALES (col1) SELECT col1 FROM STAGING.RAW;
        UPDATE DW.DIM_DATE SET is_current = 0;
        DELETE FROM STAGING.TEMP_TABLE WHERE processed = 1;
        $$
        """
        targets = SQLAnalyzer.extract_write_tables(ddl)
        names = [t.upper() for t in targets]
        assert "DW.FACT_SALES" in names
        assert "DW.DIM_DATE" in names
        assert "STAGING.TEMP_TABLE" in names

    def test_read_tables_excludes_write_targets(self):
        ddl = """
        AS $$
        INSERT INTO DW.FACT_SALES SELECT * FROM STAGING.RAW_SALES;
        $$
        """
        reads = SQLAnalyzer.extract_read_tables(ddl)
        writes = SQLAnalyzer.extract_write_tables(ddl)
        read_names = [t.upper() for t in reads]
        write_names = [t.upper() for t in writes]
        assert "DW.FACT_SALES" in write_names
        assert "DW.FACT_SALES" not in read_names
        assert "STAGING.RAW_SALES" in read_names

    def test_cte_names_excluded_from_reads(self):
        ddl = """
        AS $$
        WITH staging_cte AS (
            SELECT id, amount FROM STAGING.RAW_SALES
        )
        INSERT INTO DW.FACT_SALES SELECT * FROM staging_cte;
        $$
        """
        reads = SQLAnalyzer.extract_read_tables(ddl)
        read_names = [t.upper() for t in reads]
        assert "STAGING_CTE" not in read_names
        assert "STAGING.RAW_SALES" in read_names

    def test_comment_stripping(self):
        ddl = """
        AS $$
        -- CALL OLD_PROC();
        /* INSERT INTO JUNK.TABLE1 SELECT 1; */
        INSERT INTO DW.FACT_SALES SELECT * FROM STAGING.RAW;
        $$
        """
        writes = SQLAnalyzer.extract_write_tables(ddl)
        write_names = [t.upper() for t in writes]
        assert "DW.FACT_SALES" in write_names
        assert "JUNK.TABLE1" not in write_names

    def test_deep_nested_writes(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE NESTED_PROC()
        RETURNS STRING LANGUAGE SQL
        AS $$
        BEGIN
            IF (TRUE) THEN
                INSERT INTO DW.INNER_TABLE SELECT * FROM STAGING.SRC;
            END IF;
        END;
        $$;
        """
        writes = SQLAnalyzer.extract_write_tables(ddl)
        write_names = [t.upper() for t in writes]
        assert "DW.INNER_TABLE" in write_names

    def test_extract_calls_exact_match(self):
        ddl = """
        AS $$
        CALL LOAD_DATA();
        $$
        """
        known = ["LOAD_DATA", "LOAD_DATA_FULL", "PRELOAD_DATA"]
        calls = SQLAnalyzer.extract_calls(ddl, known)
        assert "LOAD_DATA" in calls
        assert "LOAD_DATA_FULL" not in calls
        assert "PRELOAD_DATA" not in calls

    def test_extract_calls_resolves_known(self):
        ddl = """
        AS $$
        CALL SCHEMA1.LOAD_DIM_PRODUCT();
        CALL LOAD_FACT_SALES();
        CALL UNKNOWN_PROC();
        $$
        """
        known = ["LOAD_DIM_PRODUCT", "LOAD_FACT_SALES"]
        calls = SQLAnalyzer.extract_calls(ddl, known)
        assert "LOAD_DIM_PRODUCT" in calls
        assert "LOAD_FACT_SALES" in calls
        assert "UNKNOWN_PROC" not in calls

    def test_merge_extracts_write_target(self):
        ddl = """
        AS $$
        MERGE INTO DW.DIM_PRODUCT tgt
        USING STAGING.RAW_PRODUCTS src ON tgt.id = src.id
        WHEN MATCHED THEN UPDATE SET tgt.name = src.name
        WHEN NOT MATCHED THEN INSERT (id, name) VALUES (src.id, src.name);
        $$
        """
        writes = SQLAnalyzer.extract_write_tables(ddl)
        reads = SQLAnalyzer.extract_read_tables(ddl)
        write_names = [w.upper() for w in writes]
        read_names = [r.upper() for r in reads]
        assert "DW.DIM_PRODUCT" in write_names
        assert "DW.DIM_PRODUCT" not in read_names

    def test_truncate_detected_as_write(self):
        ddl = """
        AS $$
        TRUNCATE TABLE DW.STAGING_TMP;
        INSERT INTO DW.STAGING_TMP SELECT * FROM SRC.DATA;
        $$
        """
        writes = SQLAnalyzer.extract_write_tables(ddl)
        write_names = [w.upper() for w in writes]
        assert "DW.STAGING_TMP" in write_names

    def test_multiple_ctes_all_excluded(self):
        ddl = """
        AS $$
        WITH
            cte_a AS (SELECT id FROM DW.TABLE_A),
            cte_b AS (SELECT id FROM DW.TABLE_B)
        SELECT * FROM cte_a JOIN cte_b ON cte_a.id = cte_b.id;
        $$
        """
        reads = SQLAnalyzer.extract_read_tables(ddl)
        read_names = [r.upper() for r in reads]
        assert "CTE_A" not in read_names
        assert "CTE_B" not in read_names
        assert "DW.TABLE_A" in read_names
        assert "DW.TABLE_B" in read_names

    def test_double_slash_preserved_in_sql(self):
        """// is NOT a SQL comment — _strip_comments should NOT remove it."""
        body = "// this line stays\nINSERT INTO DW.T1 SELECT 1;"
        cleaned = SQLAnalyzer._strip_comments(body)
        assert "//" in cleaned

    def test_block_comment_spanning_lines(self):
        ddl = """
        AS $$
        /*
        INSERT INTO PHANTOM.TABLE1
        SELECT * FROM PHANTOM.TABLE2;
        */
        INSERT INTO DW.ACTUAL SELECT * FROM DW.SRC;
        $$
        """
        writes = SQLAnalyzer.extract_write_tables(ddl)
        reads = SQLAnalyzer.extract_read_tables(ddl)
        assert "PHANTOM.TABLE1" not in [w.upper() for w in writes]
        assert "DW.ACTUAL" in [w.upper() for w in writes]
        assert "DW.SRC" in [r.upper() for r in reads]

    def test_calls_in_comments_ignored(self):
        ddl = """
        AS $$
        -- CALL DEAD_PROC();
        /* CALL ALSO_DEAD(); */
        CALL ALIVE_PROC();
        $$
        """
        known = ["DEAD_PROC", "ALSO_DEAD", "ALIVE_PROC"]
        calls = SQLAnalyzer.extract_calls(ddl, known)
        assert "ALIVE_PROC" in calls
        assert "DEAD_PROC" not in calls
        assert "ALSO_DEAD" not in calls

    def test_extract_calls_empty_known(self):
        ddl = "AS $$ CALL SOME_PROC(); $$"
        calls = SQLAnalyzer.extract_calls(ddl, [])
        assert calls == []

    def test_sql_ops_count_precise(self):
        body = "INSERT INTO T1 SELECT 1; INSERT INTO T2 SELECT 2; UPDATE T3 SET x=1; DELETE FROM T4 WHERE 1=1;"
        count = SQLAnalyzer._count_sql_ops(body)
        assert count == 4

    def test_sql_ops_no_false_positives(self):
        body = "SELECT * FROM UPDATES WHERE inserted = 1 AND deleted = 0 AND merged IS NULL;"
        count = SQLAnalyzer._count_sql_ops(body)
        assert count == 0

    def test_sql_ops_no_false_match_last_update(self):
        body = "SELECT LAST_UPDATE FROM T WHERE is_truncated = 1;"
        count = SQLAnalyzer._count_sql_ops(body)
        assert count == 0

    def test_truncate_only_detected_as_write(self):
        ddl = "AS $$ TRUNCATE TABLE DW.STAGING_TMP; $$"
        writes = SQLAnalyzer.extract_write_tables(ddl)
        write_names = [w.upper() for w in writes]
        assert "DW.STAGING_TMP" in write_names


# ---------------------------------------------------------------------------
# View analysis
# ---------------------------------------------------------------------------

class TestViewClassification:

    def test_simple_view(self):
        ddl = "CREATE VIEW V_ACTIVE_PRODUCTS AS SELECT id, name FROM PRODUCTS WHERE active = 1;"
        result = SQLAnalyzer.analyze_view("V_ACTIVE_PRODUCTS", ddl)
        assert result["category"] == "Simple View"
        assert result["object_type"] == "view"

    def test_join_view(self):
        ddl = """
        CREATE VIEW V_ORDER_DETAILS AS
        SELECT o.id, c.name, p.title
        FROM ORDERS o
        JOIN CUSTOMERS c ON o.customer_id = c.id
        JOIN PRODUCTS p ON o.product_id = p.id;
        """
        result = SQLAnalyzer.analyze_view("V_ORDER_DETAILS", ddl)
        assert result["category"] == "Join View"
        deps = [d.upper() for d in result["dependencies"]]
        assert "ORDERS" in deps
        assert "CUSTOMERS" in deps
        assert "PRODUCTS" in deps

    def test_aggregation_view(self):
        ddl = """
        CREATE VIEW V_DAILY_SALES AS
        SELECT sale_date, SUM(amount) AS total, COUNT(*) AS cnt
        FROM SALES
        GROUP BY sale_date;
        """
        result = SQLAnalyzer.analyze_view("V_DAILY_SALES", ddl)
        assert result["category"] == "Aggregation View"

    def test_nested_view_with_cte(self):
        ddl = """
        CREATE VIEW V_TOP_CUSTOMERS AS
        WITH ranked AS (
            SELECT customer_id, SUM(amount) AS total
            FROM ORDERS
            GROUP BY customer_id
        )
        SELECT r.customer_id, c.name, r.total
        FROM ranked r
        JOIN CUSTOMERS c ON r.customer_id = c.id
        WHERE r.total > 1000;
        """
        result = SQLAnalyzer.analyze_view("V_TOP_CUSTOMERS", ddl)
        assert result["category"] == "Nested View"

    def test_materialized_view(self):
        ddl = "CREATE MATERIALIZED VIEW MV_DAILY AS SELECT day, SUM(amt) FROM SALES GROUP BY day;"
        result = SQLAnalyzer.analyze_view("MV_DAILY", ddl)
        assert result["category"] == "Materialized"

    def test_legacy_view(self):
        ddl = "CREATE VIEW V_JUNK_OLD AS SELECT * FROM DW.TEMP_DATA;"
        result = SQLAnalyzer.analyze_view("V_JUNK_OLD", ddl)
        assert result["category"] == "Simple View"
        assert result["is_legacy"] is True

    def test_view_sources_extraction(self):
        ddl = """
        CREATE VIEW V_REPORT AS
        SELECT a.id, b.val
        FROM SCHEMA1.TABLE_A a
        JOIN SCHEMA2.TABLE_B b ON a.id = b.a_id;
        """
        sources = SQLAnalyzer.extract_view_sources(ddl)
        names = [s.upper() for s in sources]
        assert "SCHEMA1.TABLE_A" in names
        assert "SCHEMA2.TABLE_B" in names

    def test_view_with_subquery(self):
        ddl = """
        CREATE VIEW V_SUB AS
        SELECT * FROM (SELECT id, name FROM PRODUCTS WHERE active = 1) sub
        WHERE sub.id > 100;
        """
        result = SQLAnalyzer.analyze_view("V_SUB", ddl)
        assert result["category"] == "Nested View"

    def test_view_cte_names_excluded_from_deps(self):
        ddl = """
        CREATE VIEW V_CTE_TEST AS
        WITH helper AS (SELECT id FROM DW.SOURCE_TABLE)
        SELECT * FROM helper;
        """
        result = SQLAnalyzer.analyze_view("V_CTE_TEST", ddl)
        dep_names = [d.upper() for d in result["dependencies"]]
        assert "HELPER" not in dep_names
        assert "DW.SOURCE_TABLE" in dep_names

    def test_view_join_plus_agg_is_aggregation(self):
        ddl = """
        CREATE VIEW V_AGG_JOIN AS
        SELECT s.store_id, SUM(f.amount)
        FROM SALES f JOIN STORES s ON f.store_id = s.id
        GROUP BY s.store_id;
        """
        result = SQLAnalyzer.analyze_view("V_AGG_JOIN", ddl)
        assert result["category"] == "Aggregation View"

    def test_legacy_view_preserves_structure(self):
        ddl = """
        CREATE VIEW V_DEV_JOIN AS
        SELECT a.id, b.name
        FROM DW_DEV.TABLE_A a JOIN DW_DEV.TABLE_B b ON a.id = b.id;
        """
        result = SQLAnalyzer.analyze_view("V_DEV_JOIN", ddl)
        assert result["category"] == "Join View"
        assert result["is_legacy"] is True


# ---------------------------------------------------------------------------
# Table analysis
# ---------------------------------------------------------------------------

class TestTableClassification:

    def test_regular_table(self):
        result = SQLAnalyzer.analyze_table("FACT_SALES", "CREATE TABLE FACT_SALES (id INT, amount DECIMAL);")
        assert result["category"] == "Table"
        assert result["object_type"] == "table"

    def test_legacy_table(self):
        result = SQLAnalyzer.analyze_table("OLD_BAK_DATA", "CREATE TABLE OLD_BAK_DATA (id INT);")
        assert result["category"] == "Table"
        assert result["is_legacy"] is True

    def test_table_no_ddl(self):
        result = SQLAnalyzer.analyze_table("DIM_DATE")
        assert result["category"] == "Table"
        assert result["loc"] == 0

    def test_legacy_table_by_name_only(self):
        result = SQLAnalyzer.analyze_table("JUNK_SCRATCH_DATA")
        assert result["category"] == "Table"
        assert result["is_legacy"] is True

    def test_table_schema_propagated(self):
        result = SQLAnalyzer.analyze_table("MY_TABLE", "", schema_name="STAGING")
        assert result["schema_name"] == "STAGING"
        assert result["object_type"] == "table"


# ---------------------------------------------------------------------------
# Hash and LOC
# ---------------------------------------------------------------------------

class TestUtilities:

    def test_loc_counts_non_empty(self):
        ddl = "line1\n\nline3\n   \nline5"
        assert SQLAnalyzer._count_loc(ddl) == 3

    def test_hash_deterministic(self):
        ddl = "SELECT 1;"
        h1 = SQLAnalyzer._hash(ddl)
        h2 = SQLAnalyzer._hash(ddl)
        assert h1 == h2
        assert len(h1) == 64

    def test_hash_changes_on_edit(self):
        assert SQLAnalyzer._hash("SELECT 1;") != SQLAnalyzer._hash("SELECT 2;")


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

class TestLanguageDetection:

    def test_detect_sql_explicit(self):
        ddl = "CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL AS $$ SELECT 1; $$;"
        assert SQLAnalyzer.detect_language(ddl) == "sql"

    def test_detect_javascript(self):
        ddl = "CREATE PROCEDURE P() RETURNS STRING LANGUAGE JAVASCRIPT AS $$ var x = 1; $$;"
        assert SQLAnalyzer.detect_language(ddl) == "javascript"

    def test_detect_snowflake_scripting_declare(self):
        ddl = """
        CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL
        AS $$
        DECLARE my_var INT;
        BEGIN
            my_var := 10;
            INSERT INTO DW.T1 VALUES (my_var);
        END;
        $$;
        """
        assert SQLAnalyzer.detect_language(ddl) == "snowflake_scripting"

    def test_detect_snowflake_scripting_execute_immediate(self):
        ddl = """
        CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL
        AS $$
        BEGIN
            EXECUTE IMMEDIATE 'INSERT INTO DW.T1 VALUES (1)';
        END;
        $$;
        """
        assert SQLAnalyzer.detect_language(ddl) == "snowflake_scripting"

    def test_detect_snowflake_scripting_let(self):
        ddl = """
        CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL
        AS $$
        BEGIN
            LET x := 10;
            INSERT INTO DW.T1 VALUES (x);
        END;
        $$;
        """
        assert SQLAnalyzer.detect_language(ddl) == "snowflake_scripting"

    def test_detect_snowflake_scripting_resultset(self):
        ddl = """
        CREATE PROCEDURE P() RETURNS TABLE() LANGUAGE SQL
        AS $$
        DECLARE rs RESULTSET;
        BEGIN
            rs := (SELECT * FROM DW.T1);
            RETURN TABLE(rs);
        END;
        $$;
        """
        assert SQLAnalyzer.detect_language(ddl) == "snowflake_scripting"

    def test_detect_sql_no_language_clause(self):
        ddl = "AS $$ INSERT INTO DW.T1 SELECT 1; $$"
        assert SQLAnalyzer.detect_language(ddl) == "sql"

    def test_detect_sql_begin_end_no_markers(self):
        """BEGIN...END without scripting markers is still sql."""
        ddl = """
        AS $$
        BEGIN
            INSERT INTO DW.T1 SELECT 1;
        END;
        $$
        """
        assert SQLAnalyzer.detect_language(ddl) == "sql"


# ---------------------------------------------------------------------------
# JavaScript procedure support
# ---------------------------------------------------------------------------

class TestJavaScriptProcedures:

    def test_js_procedure_extracts_tables(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE JS_LOADER()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        var stmt = snowflake.createStatement({sqlText: "INSERT INTO DW.TARGET SELECT * FROM STAGING.SRC"});
        stmt.execute();
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("JS_LOADER", ddl, [])
        assert result["language"] == "javascript"
        assert result["parse_method"] == "js_tokenizer"
        assert "DW.TARGET" in result["target_tables"]
        assert "STAGING.SRC" in result["dependencies"]

    def test_js_procedure_multiple_statements(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE JS_MULTI()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        var s1 = snowflake.createStatement({sqlText: "TRUNCATE TABLE DW.STAGING_TMP"});
        s1.execute();
        var s2 = snowflake.createStatement({sqlText: "INSERT INTO DW.STAGING_TMP SELECT * FROM SRC.DATA"});
        s2.execute();
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("JS_MULTI", ddl, [])
        assert "DW.STAGING_TMP" in result["target_tables"]

    def test_js_procedure_single_quotes(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE JS_SQ()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        var stmt = snowflake.createStatement({sqlText: 'INSERT INTO DW.T1 SELECT * FROM DW.SRC'});
        stmt.execute();
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("JS_SQ", ddl, [])
        assert "DW.T1" in result["target_tables"]

    def test_js_procedure_backticks(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE JS_BT()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        var stmt = snowflake.createStatement({sqlText: `INSERT INTO DW.T1 SELECT * FROM DW.SRC`});
        stmt.execute();
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("JS_BT", ddl, [])
        assert "DW.T1" in result["target_tables"]

    def test_js_comment_not_extracted(self):
        """// comments in JS bodies should be stripped before SQL extraction."""
        ddl = """
        CREATE OR REPLACE PROCEDURE JS_COMMENTED()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        // var old = snowflake.createStatement({sqlText: "INSERT INTO JUNK.OLD SELECT 1"});
        var stmt = snowflake.createStatement({sqlText: "INSERT INTO DW.REAL SELECT 1"});
        stmt.execute();
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("JS_COMMENTED", ddl, [])
        assert "DW.REAL" in result["target_tables"]
        assert "JUNK.OLD" not in result["target_tables"]

    def test_js_dynamic_sql_detection(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE JS_DYN()
        RETURNS STRING
        LANGUAGE JAVASCRIPT
        AS $$
        var tbl = "DW.TARGET";
        var sql = "INSERT INTO " + tbl + " SELECT 1";
        var stmt = snowflake.createStatement({sqlText: sql});
        stmt.execute();
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("JS_DYN", ddl, [])
        assert result["has_dynamic_sql"] is True


# ---------------------------------------------------------------------------
# Single-quote body extraction
# ---------------------------------------------------------------------------

class TestSingleQuoteBody:

    def test_single_quote_body_extraction(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE SQ_PROC()
        RETURNS STRING
        LANGUAGE SQL
        AS 'INSERT INTO DW.T1 SELECT * FROM STAGING.SRC;'
        """
        result = SQLAnalyzer.analyze_procedure("SQ_PROC", ddl, [])
        assert "DW.T1" in result["target_tables"]
        assert "STAGING.SRC" in result["dependencies"]

    def test_single_quote_body_with_escaped_quotes(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE SQ_ESC()
        RETURNS STRING
        LANGUAGE SQL
        AS 'INSERT INTO DW.T1 VALUES (''hello'', 1);'
        """
        body = SQLAnalyzer._extract_body_sql(ddl)
        assert "hello" in body
        assert "''" not in body

    def test_single_quote_body_extraction_method(self):
        ddl = "CREATE PROCEDURE P() RETURNS STRING AS 'SELECT 1;'"
        body = SQLAnalyzer._extract_body_sql(ddl)
        assert body == "SELECT 1;"


# ---------------------------------------------------------------------------
# EXECUTE IMMEDIATE / dynamic SQL
# ---------------------------------------------------------------------------

class TestExecuteImmediate:

    def test_execute_immediate_flags_dynamic_sql(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE DYN_SQL()
        RETURNS STRING LANGUAGE SQL
        AS $$
        DECLARE sql_str STRING;
        BEGIN
            sql_str := 'INSERT INTO DW.T1 SELECT 1';
            EXECUTE IMMEDIATE sql_str;
        END;
        $$;
        """
        result = SQLAnalyzer.analyze_procedure("DYN_SQL", ddl, [])
        assert result["has_dynamic_sql"] is True
        assert result["language"] == "snowflake_scripting"

    def test_no_dynamic_sql_by_default(self):
        ddl = """
        CREATE OR REPLACE PROCEDURE STATIC_SQL()
        RETURNS STRING LANGUAGE SQL
        AS $$ INSERT INTO DW.T1 SELECT 1; $$;
        """
        result = SQLAnalyzer.analyze_procedure("STATIC_SQL", ddl, [])
        assert result["has_dynamic_sql"] is False


# ---------------------------------------------------------------------------
# MERGE double-counting fix
# ---------------------------------------------------------------------------

class TestMergeCount:

    def test_merge_counted_once(self):
        body = """
        MERGE INTO DW.TARGET tgt
        USING STAGING.SRC src ON tgt.id = src.id
        WHEN MATCHED THEN UPDATE SET tgt.name = src.name
        WHEN NOT MATCHED THEN INSERT (id, name) VALUES (src.id, src.name);
        """
        count = SQLAnalyzer._count_sql_ops(body)
        assert count == 1

    def test_merge_plus_separate_insert(self):
        body = """
        MERGE INTO DW.TARGET tgt
        USING STAGING.SRC src ON tgt.id = src.id
        WHEN MATCHED THEN UPDATE SET tgt.name = src.name
        WHEN NOT MATCHED THEN INSERT (id, name) VALUES (src.id, src.name);
        INSERT INTO DW.LOG SELECT 'merge done';
        """
        count = SQLAnalyzer._count_sql_ops(body)
        assert count == 2


# ---------------------------------------------------------------------------
# Legacy flag (Phase 2)
# ---------------------------------------------------------------------------

class TestLegacyFlag:

    def test_check_legacy_matches_name(self):
        is_legacy, reason = SQLAnalyzer.check_legacy("JUNK_LOADER", "DW")
        assert is_legacy is True
        assert "JUNK" in reason

    def test_check_legacy_matches_schema(self):
        is_legacy, reason = SQLAnalyzer.check_legacy("NORMAL_PROC", "DW_DEV")
        assert is_legacy is True
        assert "DEV" in reason

    def test_check_legacy_no_match(self):
        is_legacy, reason = SQLAnalyzer.check_legacy("NORMAL_PROC", "DW")
        assert is_legacy is False
        assert reason == ""

    def test_check_legacy_name_only(self):
        is_legacy, reason = SQLAnalyzer.check_legacy("DEV_SCRATCH", "")
        assert is_legacy is True
        assert "DEV" in reason

    def test_check_legacy_multiple_patterns(self):
        is_legacy, reason = SQLAnalyzer.check_legacy("JUNK_LOADER", "DW_BAK")
        assert is_legacy is True
        assert "JUNK" in reason
        assert "BAK" in reason

    def test_configurable_legacy_patterns(self):
        original = SQLAnalyzer.LEGACY_PATTERNS
        try:
            SQLAnalyzer.LEGACY_PATTERNS = [
                (r'(?<![a-zA-Z0-9])DEPRECATED(?![a-zA-Z0-9])', "Deprecated marker"),
            ]
            is_legacy, reason = SQLAnalyzer.check_legacy("DEPRECATED_PROC", "DW")
            assert is_legacy is True
            assert "Deprecated" in reason

            is_legacy, _ = SQLAnalyzer.check_legacy("JUNK_LOADER", "DW")
            assert is_legacy is False
        finally:
            SQLAnalyzer.LEGACY_PATTERNS = original

    def test_legacy_false_positive_guards(self):
        """DEVICE, BAKERY should not trigger legacy."""
        is_legacy, _ = SQLAnalyzer.check_legacy("LOAD_DEVICE_DATA", "DW")
        assert is_legacy is False
        is_legacy, _ = SQLAnalyzer.check_legacy("PROCESS_BAKERY", "STAGING")
        assert is_legacy is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ---------------------------------------------------------------------------
# Pre-defense review findings
# ---------------------------------------------------------------------------

def _proc(body, name="SP_T"):
    return (f"CREATE OR REPLACE PROCEDURE DW.{name}()\nRETURNS STRING\nLANGUAGE SQL\n"
            f"EXECUTE AS CALLER\nAS $$\n{body}\n$$;")


class TestReviewFindings:

    def test_concatenated_dynamic_target_is_not_a_table(self):
        ddl = _proc("LET q STRING := 'INSERT INTO DW.' || :tbl || ' SELECT * FROM STG.X';\n"
                    "EXECUTE IMMEDIATE :q;")
        r = SQLAnalyzer.analyze_procedure("SP_T", ddl, ["SP_T"])
        assert all(t and not t.endswith(".") for t in r["target_tables"])
        assert all(d and not d.endswith(".") for d in r["dependencies"])

    def test_audit_columns_do_not_make_etl_control(self):
        ddl = _proc("UPDATE DW.DIM_X SET etl_updated_at = CURRENT_TIMESTAMP();\nCALL DW.SP_LOG('done');")
        category, _ = SQLAnalyzer.classify_procedure("SP_T", ddl, call_count=1, called_by_count=0)
        assert category != "ETL Control"

    def test_batch_control_table_is_still_etl_control(self):
        ddl = _proc("UPDATE CONTROL.ETL_BATCH SET status = 'DONE';\nCALL DW.SP_LOG('done');")
        category, _ = SQLAnalyzer.classify_procedure("SP_T", ddl, call_count=1, called_by_count=0)
        assert category == "ETL Control"

    def test_create_table_as_is_a_write_not_a_read(self):
        ddl = _proc("CREATE OR REPLACE TABLE DW.T9 AS SELECT * FROM DW.S1;")
        r = SQLAnalyzer.analyze_procedure("SP_T", ddl, ["SP_T"])
        assert "DW.T9" in r["target_tables"]
        assert "DW.T9" not in r["dependencies"]
        assert "DW.S1" in r["dependencies"]

    def test_double_dash_inside_string_keeps_rest_of_line(self):
        ddl = _proc("INSERT INTO DW.T1 SELECT 'a--b' FROM DW.S1; CALL DW.SP_Y();")
        r = SQLAnalyzer.analyze_procedure("SP_T", ddl, ["SP_T", "SP_Y"])
        assert r["calls"] == ["SP_Y"]
        assert "DW.S1" in r["dependencies"]

    def test_block_comment_markers_inside_strings_are_kept(self):
        ddl = _proc("INSERT INTO DW.T1 SELECT '/*' FROM DW.S1;\nCALL DW.SP_Y();\nINSERT INTO DW.T2 SELECT '*/' FROM DW.S2;")
        r = SQLAnalyzer.analyze_procedure("SP_T", ddl, ["SP_T", "SP_Y"])
        assert r["calls"] == ["SP_Y"]
        assert {"DW.S1", "DW.S2"} <= set(r["dependencies"])

    def test_real_comments_are_still_removed(self):
        ddl = _proc("-- CALL DW.SP_Y();\n/* CALL DW.SP_Z(); */\nINSERT INTO DW.T1 SELECT 1 FROM DW.S1; -- it's fine")
        r = SQLAnalyzer.analyze_procedure("SP_T", ddl, ["SP_T", "SP_Y", "SP_Z"])
        assert r["calls"] == []
        assert r["target_tables"] == ["DW.T1"]

    def test_js_url_in_string_does_not_hide_sql(self):
        ddl = ("CREATE OR REPLACE PROCEDURE DW.SP_T()\nRETURNS STRING\nLANGUAGE JAVASCRIPT\nAS $$\n"
               'var u = "http://a"; var s = snowflake.createStatement({sqlText: "INSERT INTO DW.T1 VALUES (1)"});\n'
               "s.execute(); // done\nreturn u;\n$$;")
        r = SQLAnalyzer.analyze_procedure("SP_T", ddl, ["SP_T"])
        assert r["target_tables"] == ["DW.T1"]


# ---------------------------------------------------------------------------
# JavaScript: SQL held in a variable and passed to sqlText

def _js(body, name="SP_X"):
    return (f"CREATE OR REPLACE PROCEDURE DW.{name}()\nRETURNS STRING\nLANGUAGE JAVASCRIPT\n"
            f"EXECUTE AS CALLER\nAS $$\n{body}\nreturn 'x';\n$$;")


def _shape(ddl, names=("SP_X", "SP_CHILD", "SP_OLD")):
    r = SQLAnalyzer.analyze_procedure("SP_X", ddl, list(names))
    return r["dependencies"], r["target_tables"], r["calls"], r["has_dynamic_sql"]


class TestJsVariableSql:

    def test_plain_variable(self):
        ddl = _js('var q = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\n'
                  'var s = snowflake.createStatement({sqlText: q}); s.execute();')
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_backtick_variable(self):
        ddl = _js("const q = `INSERT INTO DW.T9\n  SELECT id\n  FROM DW.T8`;\n"
                  "snowflake.createStatement({sqlText: q}).execute();")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_backtick_interpolated_table_is_dropped(self):
        ddl = _js("let q = `INSERT INTO DW.${tgt} SELECT * FROM DW.T8 WHERE d = '${day}'`;\n"
                  "snowflake.createStatement({sqlText: q}).execute();")
        assert _shape(ddl) == (["DW.T8"], [], [], True)

    def test_plus_equals(self):
        ddl = _js("var q = 'INSERT INTO DW.T9 ';\nq += 'SELECT * FROM DW.T8 ';\n"
                  "q += \"WHERE x > 0\";\n"
                  "var s = snowflake.createStatement({sqlText: q}); s.execute();")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_runtime_suffix_never_truncates_name(self):
        ddl = _js('var q = "INSERT INTO DW.AUDIT_" + suffix + " SELECT * FROM DW.T8";\n'
                  "var s = snowflake.createStatement({sqlText: q}); s.execute();")
        reads, writes, calls, dynamic = _shape(ddl)
        assert (reads, writes, calls, dynamic) == (["DW.T8"], [], [], True)
        assert not any(t.startswith("DW.AUDIT") for t in reads + writes)

    def test_snowflake_execute_form(self):
        ddl = _js('var q = "DELETE FROM DW.T9 WHERE id IN (SELECT id FROM DW.T8)";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_call_in_variable(self):
        ddl = _js('var c = "CALL DW.SP_CHILD()";\nsnowflake.execute({sqlText: c});')
        assert _shape(ddl) == ([], [], ["SP_CHILD"], False)

    def test_reassigned_variable_analyzes_every_value(self):
        ddl = _js('var q = "INSERT INTO DW.T1 SELECT * FROM DW.T0";\n'
                  "snowflake.execute({sqlText: q});\n"
                  'q = "TRUNCATE TABLE DW.T2";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T0"], ["DW.T1", "DW.T2"], [], False)

    def test_non_sql_literal_is_ignored(self):
        ddl = _js('var msg = "INSERT INTO DW.NOT_A_TABLE failed, see FROM DW.ALSO_NOT";\n'
                  'var q = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\n'
                  "snowflake.execute({sqlText: q});\nif (!ok) { return msg; }")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_commented_sql_is_ignored(self):
        ddl = _js('// var q = "INSERT INTO DW.T_OLD SELECT * FROM DW.T_OLDSRC";\n'
                  '/* q = "DELETE FROM DW.T_GONE";\n'
                  '   snowflake.execute({sqlText: "CALL DW.SP_OLD()"}); */\n'
                  'var q = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\n'
                  "snowflake.execute({sqlText: q}); // q = \"DELETE FROM DW.T_LATE\"")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_unresolvable_value_is_dynamic_without_tables(self):
        ddl = _js("snowflake.execute({sqlText: buildSql(REPORT_NAME)});")
        assert _shape(ddl) == ([], [], [], True)
        assert SQLAnalyzer.analyze_procedure("SP_X", ddl, ["SP_X"])["parse_method"] == "js_tokenizer"


class TestJsVariableSqlRobustness:

    def test_self_concatenation_is_append(self):
        ddl = _js('var q = "INSERT INTO DW.T9 ";\nq = q + "SELECT * FROM DW.T8";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_escapes_and_line_continuation_are_decoded(self):
        ddl = _js('var q = "INSERT INTO DW.\\x54\\u0039 \\\nSELECT * FROM DW.T\\u{38}";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_quoted_sqltext_key(self):
        ddl = _js('var q = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\nsnowflake.execute({"sqlText": q});\n'
                  "snowflake.execute({'sqlText': 'DELETE FROM DW.T7'});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T7", "DW.T9"], [], False)

    def test_shorthand_property(self):
        ddl = _js("const sqlText = `INSERT INTO DW.T9 SELECT * FROM DW.T8`;\n"
                  "snowflake.execute({sqlText, binds: [1]});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_parenthesized_concatenation(self):
        ddl = _js('var q = ("INSERT INTO DW.T9 " + ("SELECT * " + "FROM DW.T8"));\n'
                  "var f = x => x;\nsnowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_unterminated_string_is_not_trusted(self):
        ddl = _js('var q = "INSERT INTO DW.T9\nsnowflake.execute({sqlText: q});')
        assert _shape(ddl) == ([], [], [], True)

    def test_sqltext_inside_a_string_is_not_a_statement(self):
        ddl = _js('var help = "usage: {sqlText: q}";\nvar q = "SELECT 1 FROM DW.T8";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], [], [], False)

    def test_resolver_failure_falls_back_to_previous_behaviour(self, monkeypatch, caplog):
        def boom(cls, body):
            raise RecursionError("too deep")
        monkeypatch.setattr(SQLAnalyzer, "_js_variable_sql", classmethod(boom))
        ddl = _js('var s = snowflake.createStatement({sqlText: "INSERT INTO DW.T1 SELECT * FROM DW.T0"});\n'
                  'var q = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\nsnowflake.execute({sqlText: q});')
        assert _shape(ddl) == (["DW.T0"], ["DW.T1"], [], True)
        assert "JS variable resolution failed for SP_X" in caplog.text

    def test_pathological_bodies_finish_quickly(self):
        import time
        bodies = ["a=" * 20000 + '"x";',
                  "var q = " + "`${" * 3000 + "}`" * 3000 + ";\nsnowflake.execute({sqlText: q});",
                  'var q = "' + "x" * 200000 + '";\nsnowflake.execute({sqlText: q});']
        for body in bodies:
            start = time.time()
            SQLAnalyzer.analyze_procedure("SP_X", _js(body), ["SP_X"])
            assert time.time() - start < 10


class TestJsResolution:
    """Values reached through other variables, arrays, properties and scopes."""

    def test_known_variable_inside_concatenation(self):
        ddl = _js('var t = "DW.T9";\nvar q = "INSERT INTO " + t + " SELECT * FROM DW.T8";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], True)  # built at runtime, values known

    def test_array_index_and_string_method(self):
        ddl = _js("var dims = ['DIM_A', 'DIM_B'];\n"
                  "for (var i = 0; i < dims.length; i++) {\n"
                  "  var d = dims[i];\n"
                  '  var q = "INSERT INTO DW." + d + " SELECT * FROM STG.RAW_" + d.replace(\'DIM_\', \'\');\n'
                  "  snowflake.createStatement({sqlText: q}).execute();\n}")
        assert _shape(ddl) == (["STG.RAW_A", "STG.RAW_B"], ["DW.DIM_A", "DW.DIM_B"], [], True)

    def test_for_of_foreach_and_push(self):
        ddl = _js("var names = ['T1'];\nnames.push('T2');\n"
                  "for (const n of names) { snowflake.execute({sqlText: `TRUNCATE TABLE DW.${n}`}); }\n"
                  "['S1', 'S2'].forEach(function (s) {\n"
                  "  snowflake.execute({sqlText: 'DELETE FROM DW.' + s.toUpperCase()});\n});")
        assert _shape(ddl) == ([], ["DW.S1", "DW.S2", "DW.T1", "DW.T2"], [], True)

    def test_object_property_values(self):
        ddl = _js("var checks = [\n"
                  '  {key: "a", sql: "SELECT COUNT(*) FROM DW.T1"},\n'
                  '  {key: "b", sql: "SELECT COUNT(*) FROM DW.T2"}\n];\n'
                  "for (var i = 0; i < checks.length; i++) {\n"
                  "  var c = checks[i];\n  snowflake.execute({sqlText: c.sql});\n}")
        assert _shape(ddl) == (["DW.T1", "DW.T2"], [], [], False)

    def test_ternary_gives_both_branches(self):
        ddl = _js('var q = full ? "TRUNCATE TABLE DW.T9" : "DELETE FROM DW.T9 WHERE d < CURRENT_DATE()";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == ([], ["DW.T9"], [], False)

    def test_parameter_shadows_outer_variable(self):
        ddl = _js('var q = "TRUNCATE TABLE DW.OUTER";\n'
                  "function run(q) { snowflake.execute({sqlText: q}); }\nrun(x);")
        assert _shape(ddl) == ([], [], [], True)

    def test_block_scoped_let(self):
        ddl = _js('let q = "DELETE FROM DW.T_OUT";\n'
                  'if (x) {\n  let q = "DELETE FROM DW.T_IN";\n  snowflake.execute({sqlText: q});\n}')
        assert _shape(ddl) == ([], ["DW.T_IN"], [], False)

    def test_keyword_table_name_is_never_truncated(self):
        js = _js('snowflake.execute({sqlText: "DELETE FROM DW.INNER"});')
        sql = _proc("DELETE FROM DW.INNER;")
        for ddl in (js, sql):
            r = SQLAnalyzer.analyze_procedure("SP_X", ddl, ["SP_X"])
            assert all(t and not t.endswith(".") for t in r["target_tables"] + r["dependencies"])

    def test_functions_keep_their_own_variables(self):
        ddl = _js('function a() { var q = "DELETE FROM DW.A1"; snowflake.execute({sqlText: q}); }\n'
                  "function b() { var q; snowflake.execute({sqlText: q}); }")
        assert _shape(ddl) == ([], ["DW.A1"], [], True)  # b's q is never assigned

    def test_inline_concatenation_is_dynamic_and_never_truncated(self):
        ddl = _js("snowflake.execute({sqlText: \"UPDATE DW.T9 SET a = 1 WHERE k = '\" + key + \"'\"});\n"
                  'snowflake.execute({sqlText: "INSERT INTO DW.AUDIT_" + sfx + " SELECT * FROM DW.T8"});')
        reads, writes, calls, dynamic = _shape(ddl)
        assert (reads, writes, calls, dynamic) == (["DW.T8"], ["DW.T9"], [], True)

    def test_create_table_as_in_js_is_a_write(self):
        ddl = _js('var q = "CREATE OR REPLACE TABLE DW.T9 AS SELECT * FROM DW.T8";\n'
                  "snowflake.execute({sqlText: q});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_regex_literal_with_quote_does_not_confuse_comments(self):
        ddl = _js("var bad = /'/.test(x); // it's old: snowflake.execute({sqlText: \"DELETE FROM DW.GONE\"})\n"
                  'var q = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\nsnowflake.execute({sqlText: q});')
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_large_body_calls_are_found_quickly(self):
        import time
        ddl = _js("var x = 1;\n" * 25000 + 'snowflake.execute({sqlText: "CALL DW.SP_CHILD()"});')
        start = time.time()
        assert _shape(ddl) == ([], [], ["SP_CHILD"], False)
        assert time.time() - start < 10


class TestJsHelperFunctions:
    """SQL routed through a helper: the parameter takes every call's argument."""

    def test_named_helper(self):
        ddl = _js("function run(sql) { snowflake.createStatement({sqlText: sql}).execute(); }\n"
                  'run("TRUNCATE TABLE DW.T9");\nrun("INSERT INTO DW.T9 SELECT * FROM DW.T8");')
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_expression_arrow_helper(self):
        ddl = _js("const exec = (q, b) => snowflake.execute({sqlText: q, binds: b});\n"
                  'exec("DELETE FROM DW.T7", []);\nvar q = "DELETE FROM DW.NOT_THIS";')
        assert _shape(ddl) == ([], ["DW.T7"], [], False)

    def test_object_method_helper_and_call_inside_it(self):
        ddl = _js("var h = { go: function (q) { return snowflake.execute({sqlText: q}); } };\n"
                  'h.go("DELETE FROM DW.T6");\nh.go("CALL DW.SP_CHILD()");')
        assert _shape(ddl) == ([], ["DW.T6"], ["SP_CHILD"], False)

    def test_helper_never_called_is_dynamic(self):
        ddl = _js("function run(sql) { snowflake.execute({sqlText: sql}); }")
        assert _shape(ddl) == ([], [], [], True)

    def test_arrow_callback_over_array(self):
        ddl = _js("['A', 'B'].forEach(t => snowflake.execute({sqlText: 'TRUNCATE TABLE DW.' + t}));")
        assert _shape(ddl) == ([], ["DW.A", "DW.B"], [], True)


class TestJsPropertyOfKnownObject:
    """`x.sql` reads only the objects x can be, not every `sql:` in the body."""

    def test_unused_object_does_not_leak(self):
        ddl = _js('var steps = [{sql: "INSERT INTO DW.T9 SELECT * FROM DW.T8"}];\n'
                  'var docs = {sql: "TRUNCATE TABLE DW.DOC_ONLY"};\n'
                  "for (var i = 0; i < steps.length; i++) {\n"
                  "  var m = steps[i];\n  snowflake.execute({sqlText: m.sql});\n}")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_two_lists_each_loop_reads_its_own(self):
        ddl = _js('var loads = [{sql: "INSERT INTO DW.A SELECT * FROM DW.SRC"}];\n'
                  'var drafts = [{sql: "DELETE FROM DW.NEVER_RUN"}];\n'
                  "for (const m of loads) { snowflake.execute({sqlText: m.sql}); }")
        assert _shape(ddl) == (["DW.SRC"], ["DW.A"], [], False)

    def test_foreach_callback_element(self):
        ddl = _js('var jobs = [{name: "a", sql: "DELETE FROM DW.J1"}, {name: "b", sql: "DELETE FROM DW.J2"}];\n'
                  'var other = {sql: "DELETE FROM DW.OTHER"};\n'
                  "jobs.forEach(function (j) { snowflake.execute({sqlText: j.sql}); });")
        assert _shape(ddl) == ([], ["DW.J1", "DW.J2"], [], False)

    def test_direct_object_variable_and_shorthand(self):
        ddl = _js('var sql = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\n'
                  "var step = {sql};\n"
                  'var spare = {sql: "DELETE FROM DW.SPARE"};\n'
                  "snowflake.execute({sqlText: step.sql});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_pushed_objects_are_followed(self):
        ddl = _js("var steps = [];\n"
                  'steps.push({sql: "DELETE FROM DW.P1"});\n'
                  'var unused = {sql: "DELETE FROM DW.UNUSED"};\n'
                  "for (const s of steps) { snowflake.execute({sqlText: s.sql}); }")
        assert _shape(ddl) == ([], ["DW.P1"], [], False)

    def test_assigned_property_falls_back_to_every_value(self):
        ddl = _js("var o = {};\n"
                  'o.sql = "INSERT INTO DW.T9 SELECT * FROM DW.T8";\n'
                  "snowflake.execute({sqlText: o.sql});")
        assert _shape(ddl) == (["DW.T8"], ["DW.T9"], [], False)

    def test_unknown_object_keeps_previous_behaviour(self):
        ddl = _js("var m = JSON.parse(cfg);\n"
                  'var known = {sql: "DELETE FROM DW.K1"};\n'
                  "snowflake.execute({sqlText: m.sql});")
        assert _shape(ddl) == ([], ["DW.K1"], [], False)

    def test_spread_object_keeps_previous_behaviour(self):
        ddl = _js('var base = {sql: "DELETE FROM DW.B1"};\n'
                  "var step = {...base, name: 'x'};\n"
                  "snowflake.execute({sqlText: step.sql});")
        assert _shape(ddl) == ([], ["DW.B1"], [], False)

    def test_known_object_without_the_property_is_dynamic(self):
        ddl = _js('var step = {name: "x"};\n'
                  'var other = {sql: "DELETE FROM DW.NOT_THIS"};\n'
                  "snowflake.execute({sqlText: step.sql});")
        assert _shape(ddl) == ([], [], [], True)

    def test_array_filled_by_index_or_unshift_keeps_every_value(self):
        for fill in ('steps[1] = {sql: "DELETE FROM DW.LATE"};',
                     'steps.unshift({sql: "DELETE FROM DW.LATE"});'):
            ddl = _js('var steps = [{sql: "DELETE FROM DW.EARLY"}];\n' + fill + "\n"
                      "for (const s of steps) { snowflake.execute({sqlText: s.sql}); }")
            assert _shape(ddl) == ([], ["DW.EARLY", "DW.LATE"], [], False), fill

    def test_bracket_assigned_property_falls_back(self):
        ddl = _js('var o = {sql: "DELETE FROM DW.OLD"};\n'
                  "o['sql'] = \"DELETE FROM DW.NEW\";\n"
                  'var spare = {sql: "DELETE FROM DW.SPARE"};\n'
                  "snowflake.execute({sqlText: o.sql});")
        assert _shape(ddl)[1] == ["DW.NEW", "DW.OLD", "DW.SPARE"]

    def test_nested_key_is_not_a_top_level_property(self):
        ddl = _js('var step = {sql: "DELETE FROM DW.TOP", meta: {sql: "DELETE FROM DW.NESTED"}};\n'
                  "snowflake.execute({sqlText: step.sql});")
        assert _shape(ddl) == ([], ["DW.TOP"], [], False)


class TestCallInsideSqlString:

    def test_call_mentioned_in_a_message_is_text(self):
        ddl = _proc("INSERT INTO DW.LOG VALUES ('step 3: CALL DW.SP_Y() failed');")
        assert SQLAnalyzer.extract_calls(ddl, ["SP_T", "SP_Y"]) == []

    def test_executed_call_string_still_counts(self):
        for body in ("EXECUTE IMMEDIATE 'CALL DW.SP_Y()';",
                     "LET q STRING := '  call DW.SP_Y(''x'')';\nEXECUTE IMMEDIATE :q;"):
            assert SQLAnalyzer.extract_calls(_proc(body), ["SP_T", "SP_Y"]) == ["SP_Y"]

    def test_real_call_with_string_argument(self):
        ddl = _proc("CALL DW.SP_Y('it''s CALL DW.SP_Z() in text');")
        assert SQLAnalyzer.extract_calls(ddl, ["SP_T", "SP_Y", "SP_Z"]) == ["SP_Y"]
