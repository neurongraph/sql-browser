"""Tests for the curated metadata layer.

The emphasis is on the additive-only guarantee - that nothing in a metadata file
can make the tool assert something the database doesn't support - because that
property is what lets every other component trust the metadata without checking
it again.
"""

import pytest

from sql_browser import metadata as md
from sql_browser.query_corrector import find_value_mismatches


def write(path, text):
    """Write a metadata file, stripping the leading indentation of a literal."""
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

def test_discover_prefers_stem_named_sidecar(tmp_path):
    source = tmp_path / "shop.db"
    source.touch()
    write(tmp_path / "sql-browser.meta.yaml", "version: 1\n")
    stem_named = write(tmp_path / "shop.meta.yaml", "version: 1\n")

    assert md.discover(source) == stem_named


def test_discover_falls_back_to_shared_name(tmp_path):
    source = tmp_path / "shop.db"
    source.touch()
    shared = write(tmp_path / "sql-browser.meta.yaml", "version: 1\n")

    assert md.discover(source) == shared


def test_discover_returns_none_when_absent(tmp_path):
    source = tmp_path / "shop.db"
    source.touch()

    assert md.discover(source) is None


def test_discover_uses_workbook_not_temporary_database(tmp_path):
    """Excel input is converted to a temp .db; the metadata sits by the .xlsx."""
    workbook = tmp_path / "book.xlsx"
    workbook.touch()
    sidecar = write(tmp_path / "book.meta.yaml", "version: 1\n")

    assert md.discover(workbook) == sidecar


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

def test_load_empty_file_is_not_an_error(tmp_path):
    path = write(tmp_path / "empty.meta.yaml", "")

    assert md.load(path).is_empty


def test_load_rejects_non_mapping(tmp_path):
    path = write(tmp_path / "list.meta.yaml", "- one\n- two\n")

    with pytest.raises(md.MetadataError):
        md.load(path)


def test_load_rejects_malformed_yaml(tmp_path):
    path = write(tmp_path / "bad.meta.yaml", "tables: [unclosed\n")

    with pytest.raises(md.MetadataError):
        md.load(path)


def test_keys_with_only_comments_load_as_empty(tmp_path):
    """A half-filled-in file - the normal state of one - must still load."""
    path = write(
        tmp_path / "partial.meta.yaml",
        """
version: 1
database:
  rules:
    # - "not written yet"
tables:
relationships:
""",
    )

    loaded = md.load(path)
    assert loaded.database.rules == []
    assert loaded.tables == {}
    assert loaded.relationships == []


def test_value_shorthand_and_blank_labels(tmp_path):
    """`P: Pending` is accepted; a scaffold's unfilled `S: ""` is dropped."""
    path = write(
        tmp_path / "v.meta.yaml",
        """
version: 1
tables:
  orders:
    columns:
      status:
        values:
          P: Pending
          S: ""
""",
    )

    values = md.load(path).column("orders", "status").values
    assert values["P"].label == "Pending"
    assert "S" not in values


# --------------------------------------------------------------------------- #
# Reconciliation: the additive-only guarantee
# --------------------------------------------------------------------------- #

def test_reconcile_drops_unknown_table(inspector):
    metadata = md.Metadata.model_validate(
        {"tables": {"ghosts": {"description": "not real"}}}
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert "ghosts" not in reconciled.tables
    assert any("ghosts" in w for w in warnings)


def test_reconcile_drops_unknown_column_but_keeps_the_table(inspector):
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {
                    "description": "orders",
                    "columns": {
                        "status": {"description": "state"},
                        "nonexistent": {"description": "nope"},
                    },
                }
            }
        }
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert reconciled.table("orders").description == "orders"
    assert "status" in reconciled.table("orders").columns
    assert "nonexistent" not in reconciled.table("orders").columns
    assert any("nonexistent" in w for w in warnings)


def test_reconcile_marks_values_absent_from_the_data(inspector):
    """A code the data doesn't hold yet is kept, marked and noted; it is not a warning."""
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {
                    "columns": {
                        "status": {
                            "values": {
                                "P": {"label": "Pending"},
                                "Z": {"label": "Invented"},
                            }
                        }
                    }
                }
            }
        }
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    values = reconciled.column("orders", "status").values
    assert {code: v.in_data for code, v in values.items()} == {"P": True, "Z": False}
    assert reconciled.notes == ["orders.status: not in the data yet: 'Z'"]
    assert not any("'Z'" in w for w in warnings)


def test_reconcile_drops_relationship_with_unknown_endpoint(inspector):
    metadata = md.Metadata.model_validate(
        {"relationships": [{"from": "orders.customer_id", "to": "ghosts.id"}]}
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert all(r.to != "ghosts.id" for r in reconciled.relationships)
    assert any("ghosts.id" in w for w in warnings)


# --------------------------------------------------------------------------- #
# Examples (few-shot pairs)
# --------------------------------------------------------------------------- #

def test_reconcile_keeps_an_example_that_matches_the_schema(inspector):
    metadata = md.Metadata.model_validate(
        {"examples": [{"question": "how many orders", "sql": "SELECT COUNT(*) FROM orders"}]}
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert len(reconciled.examples) == 1
    assert reconciled.examples[0].question == "how many orders"
    assert warnings == []


def test_reconcile_drops_an_example_referencing_an_unknown_column(inspector):
    metadata = md.Metadata.model_validate(
        {"examples": [{"question": "bad column", "sql": "SELECT nonexistent FROM orders"}]}
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert reconciled.examples == []
    assert any("bad column" in w for w in warnings)


def test_no_examples_is_not_an_error(inspector):
    reconciled, warnings = md.reconcile(md.Metadata(), inspector)

    assert reconciled.examples == []
    assert warnings == []


def test_reconcile_adds_declared_foreign_keys(inspector):
    """A database with real constraints gets a join graph with no file at all."""
    reconciled, warnings = md.reconcile(md.Metadata(), inspector)

    edges = {(r.from_, r.to) for r in reconciled.relationships}
    assert ("orders.customer_id", "customers.id") in edges
    assert all(r.declared for r in reconciled.relationships)
    assert warnings == []


def test_authored_relationship_wins_over_the_declared_duplicate(inspector):
    """The authored edge carries a note worth keeping; the FK adds nothing."""
    metadata = md.Metadata.model_validate(
        {
            "relationships": [
                {
                    "from": "orders.customer_id",
                    "to": "customers.id",
                    "note": "one customer, many orders",
                }
            ]
        }
    )

    reconciled, _ = md.reconcile(metadata, inspector)

    matching = [
        r for r in reconciled.relationships
        if (r.from_, r.to) == ("orders.customer_id", "customers.id")
    ]
    assert len(matching) == 1
    assert matching[0].note == "one customer, many orders"
    assert matching[0].declared is False


def test_unsupported_version_warns_but_still_loads(inspector):
    metadata = md.Metadata.model_validate(
        {"version": 99, "database": {"description": "from the future"}}
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert reconciled.database.description == "from the future"
    assert any("version" in w for w in warnings)


# --------------------------------------------------------------------------- #
# resolve_metadata: the entry point that must never raise
# --------------------------------------------------------------------------- #

def test_resolve_metadata_survives_a_malformed_file(inspector, db_path):
    write(db_path.with_name("shop.meta.yaml"), "tables: [unclosed\n")

    metadata, warnings = md.resolve_metadata(inspector, source_path=db_path)

    # The session still gets usable metadata - the foreign keys - plus a warning.
    assert warnings
    assert any(r.declared for r in metadata.relationships)


def test_resolve_metadata_reports_a_missing_override(inspector, tmp_path):
    metadata, warnings = md.resolve_metadata(
        inspector, override=tmp_path / "nope.meta.yaml"
    )

    assert any("not found" in w for w in warnings)
    assert metadata.relationships  # foreign keys are still read


def test_use_file_false_skips_the_sidecar_but_keeps_foreign_keys(inspector, db_path):
    write(
        db_path.with_name("shop.meta.yaml"),
        'version: 1\ndatabase:\n  description: "should be ignored"\n',
    )

    metadata, warnings = md.resolve_metadata(
        inspector, source_path=db_path, use_file=False
    )

    assert metadata.database.description is None
    assert metadata.relationships
    assert warnings == []


# --------------------------------------------------------------------------- #
# Composite foreign keys
# --------------------------------------------------------------------------- #

def test_composite_foreign_key_is_one_constraint(composite_inspector):
    """Both columns of the key must stay on a single edge, in declaration order."""
    keys = composite_inspector.get_foreign_keys("offices")

    assert keys == [
        {"table": "regions", "columns": [("country", "country"), ("region_code", "code")]}
    ]


def test_composite_key_resolves_an_implicit_parent_key(composite_inspector):
    """`REFERENCES regions` pairs each column with the parent PK at that position."""
    keys = composite_inspector.get_foreign_keys("depots")

    assert keys == [
        {"table": "regions", "columns": [("c", "country"), ("rc", "code")]}
    ]


def test_single_column_implicit_reference(composite_inspector):
    assert composite_inspector.get_foreign_keys("staff") == [
        {"table": "offices", "columns": [("office_id", "id")]}
    ]


def test_reference_to_a_parent_without_a_primary_key_is_dropped(composite_inspector):
    """Better no edge than half of one - a guessed join is worse than none."""
    assert composite_inspector.get_foreign_keys("orphans") == []


def test_composite_edge_renders_as_a_single_join(composite_inspector):
    reconciled, warnings = md.reconcile(md.Metadata(), composite_inspector)

    composite = [r for r in reconciled.relationships if r.is_composite]
    assert len(composite) == 2  # offices and depots
    described = {r.describe() for r in composite}
    assert "offices.(country, region_code) -> regions.(country, code)" in described
    assert warnings == []


def test_authored_composite_relationship_accepts_a_list(composite_inspector):
    """`from: [a, b]` is as valid as `from: "a, b"` - both are natural in YAML."""
    metadata = md.Metadata.model_validate(
        {
            "relationships": [
                {
                    "from": ["offices.country", "offices.region_code"],
                    "to": ["regions.country", "regions.code"],
                }
            ]
        }
    )

    reconciled, warnings = md.reconcile(metadata, composite_inspector)

    authored = [r for r in reconciled.relationships if not r.declared]
    assert len(authored) == 1
    assert authored[0].is_composite
    assert authored[0].from_refs == ["offices.country", "offices.region_code"]
    assert warnings == []


def test_mismatched_composite_column_counts_are_rejected(composite_inspector):
    """Two columns on one side and one on the other describes no usable join."""
    metadata = md.Metadata.model_validate(
        {
            "relationships": [
                {"from": "offices.country, offices.region_code", "to": "regions.code"}
            ]
        }
    )

    reconciled, warnings = md.reconcile(metadata, composite_inspector)

    assert all(r.declared for r in reconciled.relationships)
    assert any("column(s) on the left" in w for w in warnings)


# --------------------------------------------------------------------------- #
# resolve_label and the value corrector
# --------------------------------------------------------------------------- #

@pytest.fixture
def labelled_inspector(inspector):
    """The fixture inspector with a reconciled status dictionary attached."""
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {
                    "columns": {
                        "status": {
                            "values": {
                                "P": {"label": "Pending"},
                                "S": {"label": "Shipped", "synonyms": ["dispatched"]},
                                "C": {"label": "Cancelled"},
                            }
                        }
                    }
                }
            }
        }
    )
    inspector.metadata, inspector.metadata_warnings = md.reconcile(metadata, inspector)
    return inspector


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Shipped", "S"),
        ("shipped", "S"),
        ("  SHIPPED  ", "S"),
        ("dispatched", "S"),
        ("Cancelled", "C"),
        ("nonsense", None),
    ],
)
def test_resolve_label(labelled_inspector, value, expected):
    assert (
        md.resolve_label(labelled_inspector.metadata, "orders", "status", value)
        == expected
    )


def test_resolve_label_without_metadata_is_none(inspector):
    assert md.resolve_label(None, "orders", "status", "Shipped") is None


def test_corrector_rewrites_a_label_to_its_code(labelled_inspector):
    """The payoff: 'shipped' becomes 'S' with nothing to ask the user."""
    sql, mismatches = find_value_mismatches(
        "SELECT * FROM orders WHERE status = 'shipped'", labelled_inspector
    )

    assert "'S'" in sql
    assert "shipped" not in sql
    assert mismatches == []


def test_corrector_rewrites_a_synonym(labelled_inspector):
    sql, mismatches = find_value_mismatches(
        "SELECT * FROM orders WHERE status = 'dispatched'", labelled_inspector
    )

    assert "'S'" in sql
    assert mismatches == []


def test_corrector_leaves_a_real_code_alone(labelled_inspector):
    sql, mismatches = find_value_mismatches(
        "SELECT * FROM orders WHERE status = 'S'", labelled_inspector
    )

    assert "'S'" in sql
    assert mismatches == []


def test_corrector_still_asks_when_no_label_matches(labelled_inspector):
    """An unrecognisable value falls through to the existing interactive path."""
    _, mismatches = find_value_mismatches(
        "SELECT * FROM orders WHERE status = 'quantum'", labelled_inspector
    )

    assert len(mismatches) == 1
    assert mismatches[0]["attempted_value"] == "quantum"


def test_ambiguous_synonym_is_reported_and_not_resolved(inspector):
    """Two codes claiming one phrase can't be resolved, so it must not be guessed.

    Silently picking one would rewrite the query to a value that is *valid* -
    so nothing downstream flags it - but quite possibly not what was meant.
    """
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {
                    "columns": {
                        "status": {
                            "values": {
                                "P": {"label": "Pending", "synonyms": ["done"]},
                                "S": {"label": "Shipped", "synonyms": ["done"]},
                            }
                        }
                    }
                }
            }
        }
    )

    reconciled, warnings = md.reconcile(metadata, inspector)

    assert any("'done' is claimed by" in w for w in warnings)
    assert md.resolve_label(reconciled, "orders", "status", "done") is None
    # The unambiguous labels still work.
    assert md.resolve_label(reconciled, "orders", "status", "Shipped") == "S"


def test_ambiguous_value_falls_through_to_the_picker(inspector):
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {
                    "columns": {
                        "status": {
                            "values": {
                                "P": {"label": "Pending", "synonyms": ["done"]},
                                "S": {"label": "Shipped", "synonyms": ["done"]},
                            }
                        }
                    }
                }
            }
        }
    )
    inspector.metadata, inspector.metadata_warnings = md.reconcile(metadata, inspector)

    sql, mismatches = find_value_mismatches(
        "SELECT * FROM orders WHERE status = 'done'", inspector
    )

    assert "'done'" in sql  # left alone, not silently rewritten
    assert len(mismatches) == 1


def test_label_colliding_with_another_code_is_reported(inspector):
    """`'P'` labelled "S" while `'S'` exists is confusing enough to flag."""
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {
                    "columns": {
                        "status": {
                            "values": {"P": {"label": "S"}, "S": {"label": "Shipped"}}
                        }
                    }
                }
            }
        }
    )

    _, warnings = md.reconcile(metadata, inspector)

    assert any("is also the code" in w for w in warnings)


def test_a_single_value_needs_no_ambiguity_check(inspector):
    """One documented code can't collide with anything - no spurious warnings."""
    metadata = md.Metadata.model_validate(
        {
            "tables": {
                "orders": {"columns": {"status": {"values": {"S": {"label": "S"}}}}}
            }
        }
    )

    _, warnings = md.reconcile(metadata, inspector)

    assert warnings == []


def test_corrector_without_metadata_behaves_as_before(inspector):
    """No metadata: the label is unresolvable, so it's offered as a mismatch."""
    _, mismatches = find_value_mismatches(
        "SELECT * FROM orders WHERE status = 'shipped'", inspector
    )

    assert len(mismatches) == 1
    assert sorted(mismatches[0]["candidates"]) == ["C", "P", "S"]


# --------------------------------------------------------------------------- #
# Scaffolding
# --------------------------------------------------------------------------- #

def test_scaffold_round_trips_without_warnings(inspector, tmp_path):
    """A generated scaffold must load clean, or every session starts noisy."""
    path = write(
        tmp_path / "generated.meta.yaml", md.build_scaffold(inspector, "shop.db")
    )

    reconciled, warnings = md.reconcile(md.load(path), inspector)

    assert warnings == []
    assert set(reconciled.tables) == {"customers", "orders"}


def test_scaffold_prefills_coded_values_only(inspector, tmp_path):
    """Short codes need a dictionary; readable values don't."""
    text = md.build_scaffold(inspector, "shop.db")

    status_block = text.split("status:")[1]
    assert "values:" in status_block.split("total_cents:")[0]
    # `name` holds 'Ada'/'Grace' - self-explanatory, so no dictionary is offered.
    name_block = text.split("      name:")[1].split("      region:")[0]
    assert "values:" not in name_block


def test_scaffold_includes_every_table_and_column(inspector):
    text = md.build_scaffold(inspector, "shop.db")

    for token in ("customers:", "orders:", "customer_id:", "total_cents:", "region:"):
        assert token in text


# --------------------------------------------------------------------------- #
# Prose model, digest, and staleness
# --------------------------------------------------------------------------- #

def test_prose_treats_blank_sections_as_absent():
    """A whitespace-only section must not count as prose, or files look stale."""
    prose = md.Prose.model_validate(
        {"database": "   \n", "tables": {"orders": ""}, "relationships": "  x  "}
    )

    assert prose.database is None
    assert prose.tables == {}
    assert prose.relationships == "x"
    assert prose.is_empty is False  # relationships survived


def test_empty_prose_is_empty():
    assert md.Prose().is_empty is True


def test_prose_digest_is_stable_across_equivalent_input():
    """`""`/trailing-newline and omission must hash the same (stable staleness)."""
    a = md.Prose.model_validate({"database": "Bank data.", "examples": ""})
    b = md.Prose.model_validate({"database": "Bank data.\n"})

    assert md.prose_digest(a) == md.prose_digest(b)


def test_prose_digest_changes_when_prose_changes():
    a = md.Prose(database="Bank data.")
    b = md.Prose(database="Bank data. Amounts in GBP.")

    assert md.prose_digest(a) != md.prose_digest(b)


def test_load_prose_from_a_legacy_file_is_empty(tmp_path):
    """A structured-only sidecar has no `prose:` key; loading it must not raise."""
    path = write(
        tmp_path / "legacy.meta.yaml",
        "version: 1\ntables:\n  orders:\n    description: orders\n",
    )

    assert md.load_prose(path).is_empty


def test_load_prose_reads_an_embedded_block(tmp_path):
    path = write(
        tmp_path / "p.meta.yaml",
        "version: 1\nprose:\n  database: |\n    Bank data.\n",
    )

    assert md.load_prose(path).database == "Bank data."


# --------------------------------------------------------------------------- #
# Backward compatibility: a legacy file loads and reconciles identically
# --------------------------------------------------------------------------- #

LEGACY_SIDECAR = """\
version: 1
tables:
  orders:
    description: One row per order.
    columns:
      status:
        values:
          P: {label: Pending}
          S: {label: Shipped}
"""


def test_legacy_sidecar_loads_identically(inspector, tmp_path):
    """Adding prose support must not change how an existing file reconciles."""
    path = write(tmp_path / "legacy.meta.yaml", LEGACY_SIDECAR)

    reconciled, warnings = md.reconcile(md.load(path), inspector)

    assert reconciled.table("orders").description == "One row per order."
    assert set(reconciled.column("orders", "status").values) == {"P", "S"}
    assert warnings == []


# --------------------------------------------------------------------------- #
# regenerate_structured: RAW output, per-unit failure, section preservation
# --------------------------------------------------------------------------- #

class StubLLM:
    """A parse_prose_to_metadata that returns canned stanzas keyed by section."""

    def __init__(self, responses, fail_sections=()):
        self.responses = responses
        self.fail_sections = set(fail_sections)
        self.calls = []

    def parse_prose_to_metadata(self, section, prose_text, schema_hint, table=None):
        key = table if section == "table" else section
        self.calls.append(key)
        if key in self.fail_sections:
            raise RuntimeError("model down")
        return self.responses.get(key, {})


def test_regenerate_keeps_a_value_from_the_prose_and_leaves_out_an_invented_one(inspector):
    llm = StubLLM(
        {
            "orders": {
                "description": "orders",
                "columns": {
                    "status": {"values": {"P": {"label": "Pending"}, "Q": {"label": "Quoted"}, "ZZZ": {"label": "Bogus"}}}
                },
            }
        }
    )
    prose = md.Prose(tables={"orders": "status is a code; Q will mean quoted"})

    raw, warnings = md.regenerate_structured(prose, llm, inspector)

    assert set(raw.column("orders", "status").values) == {"P", "Q"}
    assert any("made up the value(s) 'ZZZ'" in w for w in warnings)


def test_regenerate_keeps_what_was_typed_by_hand(inspector):
    existing = md.Metadata.model_validate({"tables": {"orders": {"columns": {
        "status": {"synonyms": ["state"], "values": {"P": {"label": "Old", "synonyms": ["waiting"]}, "S": {"label": "Shipped"}}},
        "total_cents": {"unit": "cents", "description": "typed by hand"}}}}})
    llm = StubLLM({"orders": {"description": "new", "columns": {
        "status": {"synonyms": ["stage"], "values": {"P": {"label": "Pending"}}}}}})
    raw, _ = md.regenerate_structured(md.Prose(tables={"orders": "P is pending"}), llm, inspector, existing=existing)

    status = raw.column("orders", "status")
    assert status.synonyms == ["stage", "state"]
    assert (status.values["P"].label, status.values["P"].synonyms, status.values["S"].label) == ("Pending", ["waiting"], "Shipped")
    assert raw.column("orders", "total_cents").unit == "cents" and raw.table("orders").description == "new"

    raw, _ = md.regenerate_structured(md.Prose(tables={"orders": "x"}), StubLLM({}), inspector, existing=existing)
    assert raw.column("orders", "total_cents").unit == "cents"  # nothing usable from the model loses nothing


def test_one_bad_entry_is_named_and_the_rest_still_loads(tmp_path):
    path = tmp_path / "x.meta.yaml"
    path.write_text(
        "tables:\n  orders:\n    description: Orders\n    columns:\n"
        "      status:\n        synonyms: [state, 42, {a: b}]\n"
        "        values: {1: {label: One}, 2: {synonyms: [two]}, 3: {label: [x]}}\n"
        "      total: {pii: maybe, unit: INR}\n"
        "relationships:\n  - {to: a.b}\n  - {from: a.b, to: c.d}\n")
    problems = []
    metadata = md.load(path, problems)

    status = metadata.column("orders", "status")
    assert status.synonyms == ["state", "42"]
    assert {c: v.label for c, v in status.values.items()} == {"1": "One", "2": "2"}
    assert metadata.column("orders", "total").unit == "INR" and len(metadata.relationships) == 1
    assert [p.split(":")[0] for p in problems] == [
        "tables.orders.columns.status.synonyms.2", "tables.orders.columns.status.values.3.label",
        "tables.orders.columns.total.pii", "relationships.0"]
    with pytest.raises(md.MetadataError):
        md.load(path)


def test_a_filter_on_a_documented_value_is_left_alone(inspector):
    attached = md.Metadata.model_validate({"tables": {"orders": {"columns": {"status": {"values": {"Z": {"label": "Archived"}}}}}}})
    inspector.metadata, _ = md.reconcile(attached, inspector)
    sql = "SELECT * FROM orders WHERE status = 'Z'"
    assert find_value_mismatches(sql, inspector) == (sql, [])
    assert "'Z'" in find_value_mismatches("SELECT * FROM orders WHERE status = 'archived'", inspector)[0]


def test_regenerate_empty_response_warns_and_leaves_the_stanza_empty(inspector):
    llm = StubLLM({})  # every section returns {}
    prose = md.Prose(database="Some notes.")

    raw, warnings = md.regenerate_structured(prose, llm, inspector)

    assert raw.database.description is None
    assert any("database" in w and "nothing usable" in w for w in warnings)


def test_regenerate_model_failure_costs_one_stanza(inspector):
    llm = StubLLM(
        {"orders": {"description": "orders"}}, fail_sections={"database"}
    )
    prose = md.Prose(database="db notes", tables={"orders": "table notes"})

    raw, warnings = md.regenerate_structured(prose, llm, inspector)

    # The failed database call is warned about, but the table still came through.
    assert any("database" in w and "failed" in w for w in warnings)
    assert raw.table("orders").description == "orders"


def test_regenerate_preserves_a_section_with_no_prose(inspector):
    """A blank prose section copies the existing structured block untouched."""
    existing = md.Metadata.model_validate(
        {"tables": {"orders": {"description": "hand-authored", "grain": "order"}}}
    )
    llm = StubLLM({})
    prose = md.Prose(database="only the database has prose")

    raw, _ = md.regenerate_structured(prose, llm, inspector, existing=existing)

    # 'orders' had no prose, so its hand-authored block survives verbatim.
    assert raw.table("orders").description == "hand-authored"
    assert raw.table("orders").grain == "order"
    # And the database section was (attempted to be) regenerated.
    assert "database" in llm.calls
    assert "orders" not in llm.calls


# --------------------------------------------------------------------------- #
# write_document: round-trip preservation
# --------------------------------------------------------------------------- #

def test_write_document_creates_prose_and_generated_blocks(inspector, tmp_path):
    path = tmp_path / "new.meta.yaml"
    prose = md.Prose(tables={"orders": "status: P=Pending, S=Shipped"})
    raw = md.Metadata.model_validate(
        {"tables": {"orders": {"columns": {"status": {"values": {"P": {"label": "Pending"}}}}}}}
    )

    md.write_document(path, prose, raw, source_name="shop.db", model="test-model")

    text = path.read_text(encoding="utf-8")
    assert "PROSE IS CANONICAL" in text  # header comment on a fresh file
    assert "prose:" in text
    assert "from_prose_digest:" in text
    assert "test-model" in text
    # Reloading yields the same prose that was written.
    assert md.load_prose(path).tables["orders"].startswith("status:")


def test_write_document_leaves_a_prose_less_section_untouched(inspector, tmp_path):
    """Saving with empty prose must not wipe a hand-authored structured block."""
    path = write(tmp_path / "legacy.meta.yaml", LEGACY_SIDECAR)

    # Prose only mentions the database; 'orders' has no prose.
    prose = md.Prose(database="A note about the shop.")
    raw = md.regenerate_structured(prose, StubLLM({}), inspector, existing=md.load(path))[0]
    md.write_document(path, prose, raw, source_name="shop.db")

    # The hand-authored orders block is still on disk and still reconciles.
    reloaded, warnings = md.reconcile(md.load(path), inspector)
    assert reloaded.table("orders").description == "One row per order."
    assert set(reloaded.column("orders", "status").values) == {"P", "S"}

# Made with Bob


# --------------------------------------------------------------------------- #
# Review fixes: name only the bad entry, never write over what was typed
# --------------------------------------------------------------------------- #

def test_names_and_words_are_read_as_written_also_no_007_and_12_30(tmp_path):
    path = write(tmp_path / "x.meta.yaml", (
        "tables:\n  orders:\n    columns:\n      No:\n        pii: true\n        synonyms: [no, 42, 007]\n"
        "        values:\n          Yes: Active\n          007: {label: 12:30}\n          12:30: {label: 2024}\n"
        "          ~: nothing\n      2024: {description: year}\n  Off: {description: y}\n"))
    problems = []
    metadata = md.load(path, problems)

    assert problems == [] and set(metadata.tables) == {"orders", "Off"}
    columns = metadata.table("orders").columns
    assert set(columns) == {"No", "2024"} and columns["No"].pii is True
    assert columns["No"].synonyms == ["no", "42", "007"]
    assert {c: v.label for c, v in columns["No"].values.items()} == {
        "Yes": "Active", "007": "12:30", "12:30": "2024", "~": "nothing"}
    assert md.load(path).table("Off").description == "y"  # strict mode agrees


def test_a_failed_model_call_keeps_relationships_and_examples(inspector):
    existing = md.Metadata.model_validate({
        "relationships": [{"from": "orders.customer_id", "to": "customers.id"}],
        "examples": [{"question": "how many", "sql": "SELECT COUNT(*) FROM orders"}]})
    prose = md.Prose(relationships="orders join customers", examples="count orders")
    raw, warnings = md.regenerate_structured(
        prose, StubLLM({}, fail_sections={"relationships", "examples"}), inspector, existing=existing)

    assert len(raw.relationships) == 1 and len(raw.examples) == 1
    assert all("kept as it was" in w for w in warnings)


def test_a_short_invented_code_inside_a_prose_word_is_still_invented(inspector):
    llm = StubLLM({"orders": {"columns": {"status": {"values": {"Q": {"label": "Quoted"}}}}}})
    raw, warnings = md.regenerate_structured(
        md.Prose(tables={"orders": "the quoted ones"}), llm, inspector)

    assert not raw.column("orders", "status").values
    assert any("made up the value(s) 'Q'" in w for w in warnings)


def test_a_code_differing_by_case_space_or_number_form_uses_the_real_one(inspector):
    metadata = md.Metadata.model_validate({"tables": {"orders": {"columns": {
        "status": {"values": {" p ": "Pending", "s": "Shipped"}},
        "total_cents": {"values": {"1000.0": "ten"}}}}}})
    reconciled, warnings = md.reconcile(metadata, inspector)

    status = reconciled.column("orders", "status").values
    assert {c: v.in_data for c, v in status.items()} == {"P": True, "S": True}
    assert set(reconciled.column("orders", "total_cents").values) == {"1000"}
    assert len(reconciled.notes) == 3 and not any("not in the data yet" in n for n in reconciled.notes)



def test_regenerate_keeps_hand_typed_labels_and_explicit_choices(inspector):
    existing = md.Metadata.model_validate({"tables": {"orders": {"columns": {
        "status": {"default_time_column": True, "values": {"P": {"label": "Hand typed"}}},
        "total_cents": {"pii": True}}}}})
    llm = StubLLM({"orders": {"columns": {
        "status": {"values": {"P": {"synonyms": ["waiting"]}}},
        "total_cents": {"pii": False, "default_time_column": True}}}})
    raw, _ = md.regenerate_structured(md.Prose(tables={"orders": "x"}), llm, inspector, existing=existing)

    assert raw.column("orders", "status").values["P"].label == "Hand typed"
    assert raw.column("orders", "status").values["P"].synonyms == ["waiting"]
    assert raw.column("orders", "total_cents").pii is False
    flags = {c: raw.column("orders", c).default_time_column for c in ("status", "total_cents")}
    assert flags == {"status": False, "total_cents": True}


def test_an_impossible_date_or_a_non_utf8_file_is_a_metadata_error(tmp_path, inspector):
    bad_date = write(tmp_path / "a.meta.yaml", "tables:\n  orders:\n    description: 2024-13-45\n")
    binary = tmp_path / "b.meta.yaml"
    binary.write_bytes(b"tables: \xff\xfe\x00\n")
    for path in (bad_date, binary):
        with pytest.raises(md.MetadataError):
            md.load(path)
        assert md.load_prose(path).is_empty
        reconciled, warnings = md.resolve_metadata(inspector, override=path)
        assert reconciled.is_empty or reconciled.relationships
        assert any(path.name in w for w in warnings)


def test_a_label_claimed_by_a_code_in_the_data_and_one_not_is_not_ambiguous(inspector):
    metadata = md.Metadata.model_validate({"tables": {"orders": {"columns": {"status": {"values": {
        "S": {"label": "Shipped", "synonyms": ["done"]}, "Z": {"label": "Archived", "synonyms": ["done"]}}}}}}})
    inspector.metadata, warnings = md.reconcile(metadata, inspector)

    assert md.resolve_label(inspector.metadata, "orders", "status", "done") == "S"
    assert not any("claimed by" in w for w in warnings)


def test_the_database_block_keeps_hand_typed_terms_the_reply_omits(inspector):
    existing = md.Metadata.model_validate({"database": {
        "glossary": [{"term": "A", "means": "old a"}, {"term": "B", "means": "b"}],
        "rules": ["r1"], "conventions": {"currency": "cents"}}})
    llm = StubLLM({"database": {"description": "d", "glossary": [{"term": "a", "means": "new a"}]}})
    raw, _ = md.regenerate_structured(md.Prose(database="x"), llm, inspector, existing=existing)

    assert [(t.term, t.means) for t in raw.database.glossary] == [("a", "new a"), ("B", "b")]
    assert raw.database.rules == ["r1"] and raw.database.conventions == {"currency": "cents"}
    assert raw.database.description == "d"


def test_small_load_rules(tmp_path):
    path = write(tmp_path / "x.meta.yaml", (
        "notes: [x]\ntables:\n  orders:\n  customers:\n    columns:\n      name:\n"
        "      region: {values: {2: 2024, EU: {in_data: false, label: Europe}}}\n"
        "relationships:\n  - {to: a.b}\n  - {from: a.b, to: c.d}\n  - {from: a.b}\n"))
    problems = []
    metadata = md.load(path, problems)

    assert metadata.notes == []
    values = metadata.column("customers", "region").values
    assert values["2"].label == "2024" and values["EU"].in_data is True
    assert [p.split(":")[0] for p in problems] == ["relationships.0", "relationships.2"]
    assert set(metadata.tables) == {"orders", "customers"}


# --------------------------------------------------------------------------- #
# Second review: write only what reads back the same
# --------------------------------------------------------------------------- #

CONTRACT = __import__("pathlib").Path(__file__).parent / "contract" / "artmind.meta.yaml"


def _tools_db(tmp_path):
    import sqlite3
    from sql_browser.database import DatabaseInspector
    from sql_browser.profiler import profile_database

    path = tmp_path / "t.db"
    con = sqlite3.connect(str(path))
    con.executescript('CREATE TABLE lab__tools ("No" TEXT, "Weight (kg)" REAL, Lent TEXT);'
                      "INSERT INTO lab__tools VALUES ('P-7', 1.5, 'Yes'), ('P-8', 2.5, 'No'), ('P-9', 3, 'on'), ('P-1', 4, '12:30');")
    con.commit()
    con.close()
    insp = DatabaseInspector(str(path))
    insp.connect()
    insp.profile = profile_database(insp)
    return insp


def test_saving_twice_writes_names_the_loader_reads_back_the_same(tmp_path):
    insp = _tools_db(tmp_path)
    sidecar = tmp_path / "t.meta.yaml"
    text = CONTRACT.read_text().replace("            - gone\n", "            - gone\n          'on':\n            label: 'On'\n"
                                        "          '12:30':\n            label: Noon\n")
    sidecar.write_text(text + "prose:\n  tables:\n    lab__tools: |\n      tools\n")
    llm = StubLLM({"lab__tools": {"description": "One row per tool"}})
    prose = md.load_prose(sidecar)

    def save():
        existing = md.load(sidecar)
        raw, _ = md.regenerate_structured(prose, llm, insp, existing=existing)
        md.write_document(sidecar, prose, raw, source_name="t", model="m")
        return md.load(sidecar).model_dump(by_alias=True)

    first, second = save(), save()
    assert first == second
    values = first["tables"]["lab__tools"]["columns"]["Lent"]["values"]
    assert set(values) == {"Yes", "Lost", "on", "12:30"}
    assert "No" in first["tables"]["lab__tools"]["columns"]


def test_a_file_the_round_trip_parser_refuses_is_not_rewritten(tmp_path):
    sidecar = tmp_path / "x.meta.yaml"
    text = "tables:\n  a: {description: one}\n  a: {description: two}\nprose:\n  tables:\n    a: x\n"
    sidecar.write_text(text)
    problems = []
    md.load(sidecar, problems)

    assert any("'a'" in p and "twice" in p for p in problems)
    with pytest.raises(md.MetadataError):
        md.load(sidecar)
    with pytest.raises(md.MetadataError):
        md.write_document(sidecar, md.load_prose(sidecar), md.Metadata(), source_name="x")
    assert sidecar.read_text() == text


def test_a_reply_keeps_the_relationships_and_examples_it_does_not_mention(inspector):
    existing = md.Metadata.model_validate({
        "relationships": [{"from": "orders.customer_id", "to": "customers.id", "note": "typed"}],
        "examples": [{"question": "How many", "sql": "SELECT COUNT(*) FROM orders"}]})
    llm = StubLLM({"relationships": {"relationships": []}, "examples": {"examples": []}})
    raw, _ = md.regenerate_structured(md.Prose(relationships="x", examples="y"), llm, inspector, existing=existing)
    assert len(raw.relationships) == 1 and len(raw.examples) == 1

    llm = StubLLM({
        "relationships": {"relationships": [{"from": "orders.customer_id", "to": "customers.id", "note": "model"},
                                            {"from": "customers.id", "to": "orders.customer_id"}]},
        "examples": {"examples": [{"question": "how many ", "sql": "SELECT 1"}, {"question": "other", "sql": "SELECT 2"}]}})
    raw, _ = md.regenerate_structured(md.Prose(relationships="x", examples="y"), llm, inspector, existing=existing)
    assert sorted(r.note or "" for r in raw.relationships) == ["", "model"]
    assert sorted(e.sql for e in raw.examples) == ["SELECT 1", "SELECT 2"]


def test_an_unknown_key_is_a_note_and_survives_a_rewrite(tmp_path, inspector):
    sidecar = tmp_path / "x.meta.yaml"
    sidecar.write_text(
        "tables:\n  orders:\n    synonym: [sales]\n    columns:\n      status:\n        owner: me\n"
        "        values:\n          P: {label: Pending, colour: red}\n"
        "prose:\n  tables:\n    orders: |\n      orders\n")
    problems = []
    loaded = md.load(sidecar, problems)
    reconciled, warnings = md.reconcile(loaded, inspector)

    assert problems == [] and warnings == []
    assert sorted(n.split(":")[0] for n in reconciled.notes) == [
        "tables.orders", "tables.orders.columns.status", "tables.orders.columns.status.values.P"]
    assert any("'synonym'" in n for n in reconciled.notes)

    raw, _ = md.regenerate_structured(md.Prose(tables={"orders": "orders"}), StubLLM({"orders": {"description": "d"}}),
                                      inspector, existing=loaded)
    md.write_document(sidecar, md.Prose(tables={"orders": "orders"}), raw, source_name="x")
    written = sidecar.read_text()
    assert "synonym:" in written and "owner: me" in written and "colour: red" in written


def test_conventions_names_are_read_as_written(tmp_path):
    path = write(tmp_path / "x.meta.yaml", "database:\n  conventions:\n    No: x\n    dates: iso\n")
    problems = []
    metadata = md.load(path, problems)

    assert metadata.database.conventions == {"No": "x", "dates": "iso"} and problems == []


def test_number_forms_match_only_in_a_numeric_column(tmp_path):
    import sqlite3
    from sql_browser.database import DatabaseInspector

    path = tmp_path / "n.db"
    con = sqlite3.connect(str(path))
    con.executescript("CREATE TABLE t (code TEXT, n INTEGER); INSERT INTO t VALUES ('1', 1), ('2', 2);")
    con.commit()
    con.close()
    insp = DatabaseInspector(str(path))
    insp.connect()
    reconciled, _ = md.reconcile(md.Metadata.model_validate({"tables": {"t": {"columns": {
        "code": {"values": {"01": "one"}}, "n": {"values": {"01": "one"}}}}}}), insp)

    assert {c: v.in_data for c, v in reconciled.column("t", "code").values.items()} == {"01": False}
    assert {c: v.in_data for c, v in reconciled.column("t", "n").values.items()} == {"1": True}


def test_a_reply_code_is_mapped_to_the_real_or_documented_one_before_merging(inspector):
    existing = md.Metadata.model_validate({"tables": {"orders": {"columns": {"status": {"values": {
        "Later": {"label": "Typed", "synonyms": ["soon"]}}}}}}})
    llm = StubLLM({"orders": {"columns": {"status": {"values": {
        "p": {"label": "Pending"}, "later": {"label": "Not yet"}}}}}})
    raw, warnings = md.regenerate_structured(md.Prose(tables={"orders": "x"}), llm, inspector, existing=existing)

    values = raw.column("orders", "status").values
    assert set(values) == {"P", "Later"} and values["P"].label == "Pending"
    assert values["Later"].synonyms == ["soon"] and warnings == []


def test_merge_keys_load_and_repeated_keys_are_still_found(tmp_path):
    path = write(tmp_path / "m.meta.yaml", (
        "base: &base {unit: cents}\ntables:\n  orders:\n    columns:\n      total_cents:\n        <<: *base\n        description: d\n"))
    loaded = md.load(path)
    assert loaded.column("orders", "total_cents").unit == "cents"

    twice = write(tmp_path / "t.meta.yaml", "base: &b {unit: x}\ntables:\n  a:\n    <<: *b\n  a: {}\n")
    problems = []
    md.load(twice, problems)
    assert any("'a'" in p and "twice" in p for p in problems)


def test_a_matching_reply_entry_keeps_the_typed_note_cardinality_and_database_description(inspector):
    existing = md.Metadata.model_validate({
        "database": {"description": "typed description"},
        "relationships": [{"from": "orders.customer_id", "to": "customers.id", "note": "typed", "cardinality": "many_to_one"}],
        "examples": [{"question": "how many", "sql": "SELECT 1"}]})
    llm = StubLLM({
        "database": {"rules": ["r"]},
        "relationships": {"relationships": [{"from": "orders.customer_id", "to": "customers.id"}]},
        "examples": {"examples": [{"question": "How many", "sql": "SELECT 2"}]}})
    prose = md.Prose(database="x", relationships="y", examples="z")
    raw, _ = md.regenerate_structured(prose, llm, inspector, existing=existing)

    assert raw.database.description == "typed description" and raw.database.rules == ["r"]
    assert (raw.relationships[0].note, raw.relationships[0].cardinality) == ("typed", "many_to_one")
    assert [e.sql for e in raw.examples] == ["SELECT 2"]


def test_prose_line_ends_are_normalised():
    prose = md.Prose.model_validate({"database": "a\r\nb\r\n", "tables": {"orders": "x\r\ny"}})
    assert prose.database == "a\nb" and prose.tables == {"orders": "x\ny"}


def test_saving_a_file_with_bare_names_keeps_them_and_writes_them_once(tmp_path):
    insp = _tools_db(tmp_path)
    sidecar = tmp_path / "t.meta.yaml"
    sidecar.write_text(
        "tables:\n  lab__tools:\n    columns:\n      No:\n        synonyms: [tag number]\n"
        "      Lent:\n        values:\n          Yes: {label: Out, synonyms: [out]}\n          on: On\n"
        "prose:\n  tables:\n    lab__tools: |\n      tools\n")
    llm = StubLLM({"lab__tools": {"description": "d"}})
    prose = md.load_prose(sidecar)
    for _ in range(2):
        raw, _w = md.regenerate_structured(prose, llm, insp, existing=md.load(sidecar))
        md.write_document(sidecar, prose, raw, source_name="t")
        problems = []
        loaded = md.load(sidecar, problems)
        assert problems == []
        assert loaded.column("lab__tools", "No").synonyms == ["tag number"]
        assert set(loaded.column("lab__tools", "Lent").values) == {"Yes", "on"}
        assert loaded.column("lab__tools", "Lent").values["Yes"].synonyms == ["out"]
    import yaml
    assert list(yaml.safe_load(sidecar.read_text())["tables"]["lab__tools"]["columns"]) == ["No", "Lent"]
