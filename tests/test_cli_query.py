"""Tests for the non-interactive CLI query and metadata subcommands."""

import json
from pathlib import Path
import duckdb
import pytest
from typer.testing import CliRunner

from sql_browser.cli import app
from sql_browser.llm import LLMQueryTranslator

runner = CliRunner()


@pytest.fixture(autouse=True)
def no_ollama(monkeypatch):
    """Stop the translator from requiring a live Ollama during tests."""
    monkeypatch.setattr(
        "sql_browser.llm.LLMQueryTranslator._verify_ollama", lambda self: None
    )


@pytest.fixture
def duckdb_db(tmp_path: Path) -> Path:
    """Create a temporary DuckDB database populated with test tables."""
    db_file = tmp_path / "shop.duckdb"
    con = duckdb.connect(str(db_file))
    try:
        con.execute("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                title VARCHAR NOT NULL,
                category VARCHAR,
                price DOUBLE
            )
        """)
        con.execute("""
            INSERT INTO products VALUES
            (1, 'Laptop', 'electronics', 999.99),
            (2, 'Phone', 'electronics', 499.50),
            (3, 'Desk', 'furniture', 150.00)
        """)
    finally:
        con.close()
    return db_file


def _stub_translate(monkeypatch, sql: str, explanation: str = "Test explanation", confidence: str = "high"):
    def fake_translate(self, natural_language_query, schema_info, conversation_history, examples=None):
        return {
            "sql": sql,
            "explanation": explanation,
            "confidence": confidence,
        }
    monkeypatch.setattr("sql_browser.llm.LLMQueryTranslator.translate_to_sql", fake_translate)


def test_cli_query_dry_run_json(duckdb_db: Path, monkeypatch):
    _stub_translate(monkeypatch, "SELECT * FROM products")

    result = runner.invoke(
        app,
        ["query", "show all products", str(duckdb_db), "--json", "--dry-run"],
    )

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["question"] == "show all products"
    assert "products" in data["sql"]
    assert data["rows"] == []
    assert data["notes"] == "Test explanation"
    assert "warnings" in data
    assert "corrections" in data


def test_cli_query_execution_json(duckdb_db: Path, monkeypatch):
    _stub_translate(monkeypatch, "SELECT title, price FROM products ORDER BY id")

    result = runner.invoke(
        app,
        ["query", "list products and prices", str(duckdb_db), "--json"],
    )

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["question"] == "list products and prices"
    assert len(data["rows"]) == 3
    assert data["rows"][0]["title"] == "Laptop"
    assert data["rows"][0]["price"] == 999.99


def test_cli_query_human_readable_output(duckdb_db: Path, monkeypatch):
    _stub_translate(monkeypatch, "SELECT title FROM products")

    result = runner.invoke(
        app,
        ["query", "show titles", str(duckdb_db)],
    )

    assert result.exit_code == 0
    assert "Question:" in result.output
    assert "SQL:" in result.output
    assert "Laptop" in result.output


def test_cli_query_rejects_non_readonly(duckdb_db: Path, monkeypatch):
    _stub_translate(monkeypatch, "DELETE FROM products")

    result = runner.invoke(
        app,
        ["query", "delete all products", str(duckdb_db), "--json"],
    )

    assert result.exit_code != 0
    data = json.loads(result.output)
    assert "error" in data
    assert "read-only" in data["error"].lower()


def test_cli_metadata_subcommands(duckdb_db: Path, tmp_path: Path):
    meta_file = tmp_path / "custom.meta.yaml"

    # 1. metadata init
    init_res = runner.invoke(
        app,
        ["metadata", "init", str(duckdb_db), "--out", str(meta_file)],
    )
    assert init_res.exit_code == 0
    assert meta_file.exists()
    assert "products:" in meta_file.read_text()

    # 2. metadata validate
    val_res = runner.invoke(
        app,
        ["metadata", "validate", str(duckdb_db), "--metadata", str(meta_file)],
    )
    assert val_res.exit_code == 0
    assert "Metadata is valid" in val_res.output or "0 warnings" in val_res.output


def test_cli_metadata_regenerate(duckdb_db: Path, tmp_path: Path, monkeypatch):
    meta_file = tmp_path / "prose.meta.yaml"
    meta_file.write_text(
        "version: 1\n"
        "prose:\n"
        "  tables:\n"
        "    products:\n"
        "      price is the catalog price.\n"
    )

    def fake_parse(self, section, prose_text, schema_hint, table=None):
        return {
            "description": "products",
            "columns": {"price": {"description": "catalog price"}},
        }

    monkeypatch.setattr(
        "sql_browser.llm.LLMQueryTranslator.parse_prose_to_metadata", fake_parse
    )

    regen_res = runner.invoke(
        app,
        ["metadata", "regenerate", str(duckdb_db), "--metadata", str(meta_file)],
    )
    assert regen_res.exit_code == 0
    assert "catalog price" in meta_file.read_text()


# Made with Bob


def test_cli_query_tells_the_model_which_database_it_writes_for(duckdb_db: Path, monkeypatch):
    seen = []

    def fake_translate(self, *args, **kwargs):
        seen.append(self.dialect)
        return {"sql": "SELECT 1", "explanation": "", "confidence": "high"}

    monkeypatch.setattr("sql_browser.llm.LLMQueryTranslator.translate_to_sql", fake_translate)
    runner.invoke(app, ["query", "anything", str(duckdb_db), "--json"])

    assert seen == ["duckdb"]


def test_validate_json_separates_errors_from_notes(duckdb_db, tmp_path):
    """What a program that writes metadata files reads back."""
    import duckdb

    con = duckdb.connect(str(duckdb_db), read_only=True)
    table = con.execute("SHOW TABLES").fetchone()[0]
    column = next(r[0] for r in con.execute(f'DESCRIBE "{table}"').fetchall() if r[1] == "VARCHAR")
    con.close()
    meta = tmp_path / "m.yaml"
    meta.write_text(f"tables:\n  {table}:\n    columns:\n      {column}:\n        values: {{Later: Not yet}}\n")
    result = runner.invoke(app, ["metadata", "validate", str(duckdb_db), "--metadata", str(meta), "--json"])
    out = json.loads(result.stdout)
    assert result.exit_code == 0 and out["errors"] == [] and out["tables"] == [table]
    assert out["notes"] == [f"{table}.{column}: not in the data yet: 'Later'"] and out["version"]

    meta.write_text(meta.read_text() + "        pii: maybe\n  ghosts: {description: x}\n")
    result = runner.invoke(app, ["metadata", "validate", str(duckdb_db), "--metadata", str(meta), "--json"])
    assert result.exit_code == 1 and len(json.loads(result.stdout)["errors"]) == 2


def test_the_file_artmind_writes_is_read_whole(tmp_path):
    """The other half of artmind's test_sql_browser_contract.py; the sample is the same file in both."""
    import duckdb

    db = tmp_path / "s.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE lab__tools AS SELECT * FROM (VALUES ('P-7', 1.5, 'Yes'), ('P-8', 2.5, 'No'))"
                    ' t("No", "Weight (kg)", "Lent")')
    sample = Path(__file__).parent / "contract" / "artmind.meta.yaml"
    result = runner.invoke(app, ["metadata", "validate", str(db), "--metadata", str(sample), "--json"])
    out = json.loads(result.stdout)
    assert result.exit_code == 0 and out["errors"] == []
    assert out["notes"] == ["lab__tools.Lent: not in the data yet: 'Lost'"]


def _validate_json(*args):
    result = runner.invoke(app, ["metadata", "validate", *map(str, args), "--json"])
    return result, json.loads(result.stdout)


def test_validate_json_is_one_object_when_there_is_no_file(duckdb_db):
    result, out = _validate_json(duckdb_db)
    assert result.exit_code == 1 and out["errors"] and out["tables"] == [] and out["version"]


def test_validate_json_is_one_object_for_broken_yaml(duckdb_db, tmp_path):
    meta = tmp_path / "m.yaml"
    meta.write_text("tables: [unclosed\n")
    result, out = _validate_json(duckdb_db, "--metadata", meta)
    assert result.exit_code == 1 and out["errors"]


def test_validate_json_is_one_object_for_an_unreadable_database(tmp_path):
    db = tmp_path / "junk.duckdb"
    db.write_text("this is not a database")
    meta = tmp_path / "m.yaml"
    meta.write_text("version: 1\n")
    result, out = _validate_json(db, "--metadata", meta)
    assert result.exit_code == 1 and out["errors"]


def test_validate_reads_bare_no_yes_and_numbers_as_written(tmp_path):
    import duckdb

    db = tmp_path / "s.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE lab__tools AS SELECT * FROM (VALUES ('P-7', 'Yes', '007'), ('P-8', 'No', '12:30'))"
                    ' t("No", "Lent", "Code")')
    meta = tmp_path / "m.yaml"
    meta.write_text("tables:\n  lab__tools:\n    columns:\n      No:\n        synonyms: [no, 42]\n"
                    "      Lent:\n        values:\n          Yes: Out\n          No: Back\n"
                    "      Code:\n        values:\n          007: James\n          12:30: Noon\n")
    result = runner.invoke(app, ["metadata", "validate", str(db), "--metadata", str(meta), "--json"])
    out = json.loads(result.stdout)
    assert result.exit_code == 0 and out["errors"] == [] and out["notes"] == []
